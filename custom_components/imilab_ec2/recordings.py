"""Keeps the clips the cameras record on motion.

The gateway uploads a 30 s video and a photo of every motion to the Xiaomi
cloud, encrypted, and the cloud drops them after a while. This fetches them into
the media folder of Home Assistant, as `<camera>/<day>/<time>.mp4` and `.jpg`.
Neither the gateway nor the camera is involved, so it costs no battery and does
not disturb anybody who is watching.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN
from .xiaomi_cloud import Clip, ClipGone, XiaomiCloudError, decrypt_clip

if TYPE_CHECKING:
    from .coordinator import CloudSource, Ec2Coordinator

_LOGGER = logging.getLogger(__name__)

# The motion is filed once its video is complete; the video starts this many
# seconds earlier. The same for 48 clips out of 48, on two gateways.
CLIP_LEAD = 32
# The recording on the SD card has the exact start. The clip in the cloud can seem
# to start this much earlier or later than that, because its time is the one when
# it got there. Measured on 178 clips of two gateways.
EARLY = 20
LATE = 270
# After a failure, leave the cloud alone for this long.
RETRY_PAUSE = 300
# A clip that fails this often is given up.
ATTEMPTS = 5
# Never fill the disk Home Assistant itself lives on.
MIN_FREE = 2 * 1024**3
FFMPEG_TIMEOUT = 120
CLEANUP_INTERVAL = 6 * 3600

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_FILE = re.compile(r"\d{2}-\d{2}-\d{2}\.(mp4|jpg)")


def clip_name(moment: int) -> str:
    """The clip of a motion, as `<day>/<time>`, from the time of its event."""
    start = dt_util.as_local(datetime.fromtimestamp(moment - CLIP_LEAD, tz=UTC))
    return f"{start:%Y-%m-%d}/{start:%H-%M-%S}"


class DiskFull(Exception):
    """Too little space is left to go on saving."""


def remove_old(folder: Path, keep_from: date) -> int:
    """Delete the days before `keep_from`; only files this module has named."""
    removed = 0
    for day in folder.iterdir() if folder.is_dir() else ():
        if not (day.is_dir() and _DAY.fullmatch(day.name)):
            continue
        if day.name >= keep_from.isoformat():
            continue
        for file in day.iterdir():
            if _FILE.fullmatch(file.name):
                file.unlink()
                removed += 1
        if not any(day.iterdir()):
            day.rmdir()
    return removed


def write_file(target: Path, data: bytes) -> None:
    """Write a file so that nobody ever sees half of it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target.parent).free < MIN_FREE:
        raise DiskFull
    part = target.with_name(f".{target.name}.part")
    try:
        part.write_bytes(data)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)


def _read(video: Path, photo: Path) -> tuple[bytes, bytes | None]:
    return video.read_bytes(), photo.read_bytes() if photo.is_file() else None


class Recordings:
    """Saves the clips of one gateway."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Ec2Coordinator,
        cloud: CloudSource,
        days: Callable[[], int],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._journal = coordinator.journal
        self._cloud = cloud
        self._days = days
        self._task: asyncio.Task[None] | None = None
        # Clips still to be fetched, by the time of their event.
        self._pending: dict[int, Clip] = {}
        self._attempts: dict[int, int] = {}
        # The newest event of the last list; nothing was listed yet at 0.
        self._listed = 0
        # How many days back the lists have gone so far.
        self._listed_days = 0
        self._retry_at = 0.0
        self._cleanup_at = 0.0
        self._warned = False
        self.saved = 0
        self.last_error: str | None = None

    @property
    def folder(self) -> Path:
        """Where the clips of this gateway go.

        The name is settled once, so that renaming the gateway does not leave
        the older clips behind.
        """
        if not self._journal.clip_folder:
            taken = {
                other.runtime_data.recordings.folder_name
                for other in self._hass.config_entries.async_entries(DOMAIN)
                if other.entry_id != self._entry.entry_id
                and getattr(other, "runtime_data", None) is not None
                and other.runtime_data.recordings is not None
            }
            name = base = slugify(self._entry.title) or "camera"
            number = 1
            while name in taken:
                number += 1
                name = f"{base}_{number}"
            self._journal.clip_folder = name
            self._journal.save()
        media = self._hass.config.media_dirs
        root = media.get("local") or next(
            iter(media.values()), self._hass.config.path("media")
        )
        return Path(root) / DOMAIN / self._journal.clip_folder

    @property
    def days(self) -> int:
        """How many days are kept, 0 when nothing is saved."""
        return self._days()

    @property
    def busy(self) -> bool:
        """Whether there are clips to come from the cloud still."""
        return bool(self._pending) or (self._task is not None and not self._task.done())

    @property
    def folder_name(self) -> str | None:
        return self._journal.clip_folder

    @callback
    def async_check(self) -> None:
        """Start fetching if there is something to fetch."""
        if self._days() <= 0 or (self._task and not self._task.done()):
            return
        now = time.monotonic()
        if now < self._retry_at:
            return
        if self._pending or self._unlisted() or now >= self._cleanup_at:
            self._task = self._entry.async_create_background_task(
                self._hass, self._async_run(), f"{DOMAIN} clips {self._entry.title}"
            )

    def _unlisted(self) -> bool:
        """Whether there is anything the last list did not have."""
        if self._days() > self._listed_days:
            return True
        motion = self._coordinator.last_motion
        return motion is not None and int(motion.timestamp()) > self._listed

    async def _async_run(self) -> None:
        try:
            if time.monotonic() >= self._cleanup_at:
                await self._async_cleanup(self._days())
            while (days := self._days()) > 0:
                # Look for new ones between two clips: there can be hundreds of
                # old ones to fetch at first, and the latest matters most.
                if self._unlisted():
                    await self._async_list(days)
                if not self._pending:
                    break
                # One that keeps failing must not hold up the others.
                newest = max(
                    self._pending,
                    key=lambda moment: (-self._attempts.get(moment, 0), moment),
                )
                await self._async_fetch(self._pending[newest])
        except DiskFull:
            self._failed(
                f"less than {MIN_FREE // 1024**3} GB is free, not saving any more"
            )
        except (XiaomiCloudError, OSError, ValueError) as err:
            self._failed(str(err) or type(err).__name__)
        else:
            if self._warned:
                _LOGGER.info("%s: motion clips are saved again", self._entry.title)
            self._warned = False
            self.last_error = None

    def _failed(self, error: str) -> None:
        self.last_error = error
        self._retry_at = time.monotonic() + RETRY_PAUSE
        if not self._warned:
            _LOGGER.warning(
                "%s: could not save the motion clips: %s; trying again every %d min",
                self._entry.title,
                error,
                RETRY_PAUSE // 60,
            )
            self._warned = True

    async def _async_list(self, days: int) -> None:
        oldest = int(time.time()) - days * 86400
        # An event can turn up late, so look back a little further than needed.
        since = max(oldest, self._listed - 3600)
        if days > self._listed_days:
            since = oldest
        clips = await self._cloud.async_clips(since)
        done = self._journal.clips
        for clip in clips:
            if clip.time not in done:
                self._pending[clip.time] = clip
        self._journal.clips = {moment for moment in done if moment >= oldest}
        motion = self._coordinator.last_motion
        self._listed = max(
            [clip.time for clip in clips]
            + ([int(motion.timestamp())] if motion else [])
            + [self._listed]
        )
        self._listed_days = days

    def _done(self, clip: Clip) -> None:
        self._pending.pop(clip.time, None)
        self._attempts.pop(clip.time, None)
        self._journal.clips.add(clip.time)
        self._journal.save()

    async def _async_fetch(self, clip: Clip) -> None:
        name = clip_name(clip.time)
        video = self.folder / f"{name}.mp4"
        if await self._hass.async_add_executor_job(video.exists):
            self._done(clip)  # the record of what was saved got lost
            return
        moment = clip.time - CLIP_LEAD
        if any(
            moment - LATE <= at <= moment + EARLY for at in self._journal.card_filled
        ):
            self._done(clip)  # too late, it has come from the SD card meanwhile
            return
        try:
            # The photo first: whoever sees the video finds its photo as well.
            await self._async_photo(clip, video.with_suffix(".jpg"))
            data = await self._async_file(clip.video, clip.video_key, b"ftyp", 4)
            data, _ = await self.async_convert(data)
            await self._hass.async_add_executor_job(write_file, video, data)
        except ClipGone:
            _LOGGER.debug("The clip of %s is no longer in the cloud", name)
        except (XiaomiCloudError, OSError, ValueError) as err:
            attempts = self._attempts[clip.time] = self._attempts.get(clip.time, 0) + 1
            if attempts < ATTEMPTS:
                raise
            _LOGGER.warning(
                "%s: gave up on the clip of %s: %s",
                self._entry.title,
                name,
                err,
            )
        else:
            self.saved += 1
        self._done(clip)

    async def _async_photo(self, clip: Clip, target: Path) -> None:
        """Save the photo; the video is worth having without it."""
        try:
            data = await self._async_file(clip.photo, clip.photo_key, b"\xff\xd8", 0)
        except (ClipGone, ValueError) as err:
            _LOGGER.debug("No photo for %s: %s", target, err)
            return
        await self._hass.async_add_executor_job(write_file, target, data)

    async def _async_file(self, name: str, key: str, magic: bytes, at: int) -> bytes:
        data = await self._cloud.async_file(name)
        data = await self._hass.async_add_executor_job(decrypt_clip, key, data)
        if data[at : at + len(magic)] != magic:
            raise ValueError("the clip could not be decrypted")
        return data

    async def async_convert(
        self, data: bytes, *, photo: bool = False
    ) -> tuple[bytes, bytes | None]:
        """Turn the sound into AAC, which browsers can play; keep the picture.

        With `photo`, take one out of the video as well.

        The camera records G.711, and no browser plays that in an MP4. Without
        ffmpeg the clip is kept as it is, silent in a browser.
        """
        folder = Path(
            await self._hass.async_add_executor_job(
                tempfile.mkdtemp, None, f"{DOMAIN}_"
            )
        )
        source, target = folder / "in.mp4", folder / "out.mp4"
        still = folder / "photo.jpg"
        process = None
        try:
            await self._hass.async_add_executor_job(source.write_bytes, data)
            process = await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self._hass).binary,
                *("-nostdin", "-v", "error", "-y", "-i", str(source)),
                *("-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy"),
                *("-c:a", "aac", "-ar", "16000", "-b:a", "32k"),
                *("-movflags", "+faststart", str(target)),
                # The very first pictures are too bright, the camera has just
                # opened its eyes.
                *(("-ss", "1", "-frames:v", "1", str(still)) if photo else ()),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            async with asyncio.timeout(FFMPEG_TIMEOUT):
                _, errors = await process.communicate()
            if process.returncode == 0:
                return await self._hass.async_add_executor_job(_read, target, still)
            _LOGGER.debug("ffmpeg: %s", errors.decode(errors="replace")[:500])
        except (OSError, TimeoutError) as err:
            _LOGGER.debug("Could not convert a clip: %r", err)
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            await self._hass.async_add_executor_job(shutil.rmtree, folder, True)
        return data, None

    async def _async_cleanup(self, days: int) -> None:
        self._cleanup_at = time.monotonic() + CLEANUP_INTERVAL
        keep_from = (dt_util.now() - timedelta(days=days)).date()
        removed = await self._hass.async_add_executor_job(
            remove_old, self.folder, keep_from
        )
        if removed:
            _LOGGER.info(
                "%s: removed %d files older than %d days",
                self._entry.title,
                removed,
                days,
            )

    def diagnostics(self) -> dict[str, Any]:
        return {
            "days": self._days(),
            "saved_since_start": self.saved,
            "known": len(self._journal.clips),
            "pending": len(self._pending),
            "last_error": self.last_error,
        }
