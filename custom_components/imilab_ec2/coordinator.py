"""Polling coordinator for the EC2 gateway.

The camera list and its state (battery, wifi, motion) come from the gateway's
`get_camera_list`, read from the first source that works:

  * **Local** -- a valid gateway miio token, asked on the LAN every 30 min.
    Free as far as the cameras are concerned: the gateway is mains powered and
    answers from its own state, so nothing here ever wakes a camera.
  * **Cloud** -- the same call relayed by the Xiaomi cloud, for when the LAN
    does not answer; it needs only the account.
  * **Static** -- neither works. The camera list comes from the config entry;
    streaming still works, only the sensors are missing.

The last motion event comes from the gateway's event history in the cloud,
which is the only place that records when it happened.

It also keeps the record of every attempt to open a camera, and writes the
failures to the log together with the state of the gateway and of the camera.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .alive import Alive
from .backfill import Backfill
from .battery import LOW, BatteryRecord
from .card import SdCard
from .const import (
    AWAKE_ANSWER,
    DOMAIN,
    EVENT_INTERVAL,
    EVENT_LOOKBACK_DAYS,
    LOW_BATTERY_INTERVAL,
    PING_INTERVAL,
    SILENT_HOURS,
    STALE_GRACE,
    STATE_INTERVAL,
    STATE_RETRY_INTERVAL,
)
from .go2rtc_manager import Go2rtcManager
from .journal import CAMERA, Journal
from .miio import (
    WIFI_STRENGTH,
    CameraInfo,
    MiioError,
    MiioGateway,
    ping,
    unreachable,
)
from .people import People
from .recordings import Recordings
from .settings import GatewaySettings
from .stream_health import (
    Reason,
    StreamEvent,
    StreamHealth,
    describe,
    explain,
    refine,
)
from .xiaomi_cloud import Clip, ClipGone, XiaomiCloud, XiaomiCloudError

_LOGGER = logging.getLogger(__name__)

GATEWAY_ONLINE = "online"
# Not reachable on the LAN, but the cloud still talks to it.
GATEWAY_CLOUD_ONLY = "cloud_only"
GATEWAY_OFFLINE = "offline"
# What it is called in the diary, next to the slugs of the cameras.
GATEWAY = "gateway"
GATEWAY_STATES = [GATEWAY_ONLINE, GATEWAY_CLOUD_ONLY, GATEWAY_OFFLINE]
# The uptime is read some time after it was measured; a start time that moved by
# more than this means that the gateway has restarted.
BOOT_JITTER = timedelta(minutes=5)
# How long the motion history is kept for another diagnostics download.
HISTORY_TTL = 600


def _as_level(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _local(moment: datetime | None) -> str | None:
    """A time for a log message, in Home Assistant's time zone."""
    return f"{dt_util.as_local(moment):%Y-%m-%d %H:%M}" if moment else None


@dataclass
class Ec2RuntimeData:
    """Everything the platforms need, hung off the config entry."""

    coordinator: Ec2Coordinator
    go2rtc: Go2rtcManager
    gateway_id: str
    lan_host: str
    # The gateway's device registry id, which the cameras link to.
    gateway_device_id: str | None = None
    # Set during setup; keeps the Xiaomi session alive on its own.
    renewer: Any = None
    # Saves the motion clips, if that is wanted.
    recordings: Recordings | None = None
    # Finds out which motions were people.
    people: People | None = None
    # The SD card in the gateway, by the slug of the camera it is asked about.
    cards: dict[str, SdCard] = field(default_factory=dict)
    backfill: Backfill | None = None
    # Notices when a camera is gone.
    alive: Alive | None = None


def static_camera(mac: str, name: str) -> CameraInfo:
    """A camera we know exists but cannot query."""
    return CameraInfo(
        mac=mac.upper(),
        name=name,
        battery=None,
        battery_status=None,
        power=None,
        wifi=None,
        pir=None,
        night=False,
        event=None,
        version=None,
    )


def _is_factory_name(name: str) -> bool:
    """True for the gateway's built-in camera name rather than a person's.

    Every camera reports the same Chinese factory name, 小白智能摄像机电池版
    ("Xiaobai smart camera, battery edition"), which tells nobody which camera
    it is.
    """
    return not name or any("一" <= char <= "鿿" for char in name)


def camera_names(cameras: list[CameraInfo], gateway_name: str) -> dict[str, str]:
    """A readable name per camera slug.

    A name somebody chose is kept. The factory name is replaced with the
    gateway's own -- which is what people name in the Mi Home app ("Balcony")
    -- plus "camera", numbered when one gateway serves several.
    """
    unnamed = [camera for camera in cameras if _is_factory_name(camera.name)]
    names: dict[str, str] = {}
    for camera in cameras:
        if not _is_factory_name(camera.name):
            names[camera.slug] = camera.name
        elif len(unnamed) == 1:
            names[camera.slug] = f"{gateway_name} camera"
        else:
            names[camera.slug] = f"{gateway_name} camera {unnamed.index(camera) + 1}"
    return names


class CloudSource:
    """The gateway's state through the Xiaomi cloud, signed in on demand."""

    def __init__(
        self,
        cloud_factory: Callable[[], XiaomiCloud],
        credentials: Callable[[], tuple[str, str]],
        country: str,
        did: str,
        passcode: str | None = None,
    ) -> None:
        self._factory = cloud_factory
        self._credentials = credentials
        self.country = country
        self.did = did
        self._passcode = passcode
        self._cloud: XiaomiCloud | None = None

    async def _async_call(self, func):
        """Run `func(cloud)`, signing in first and once more if it is refused.

        The sign-in is inside the retry too: Xiaomi's login hosts drop the odd
        request (TLS handshake timeouts, an empty reply), and one such blip
        should not cost a poll.
        """
        for attempt in range(2):
            try:
                if self._cloud is None:
                    cloud = self._factory()
                    user_id, pass_token = self._credentials()
                    await cloud.async_login_with_token(user_id, pass_token)
                    self._cloud = cloud
                return await func(self._cloud)
            except ClipGone:
                raise
            except XiaomiCloudError:
                # A stale session looks like any other refusal; start over
                # once with a fresh sign-in before believing it.
                self._cloud = None
                if attempt:
                    raise
        return None

    async def async_camera_list(self) -> list[CameraInfo]:
        result = await self._async_call(
            lambda cloud: cloud.async_device_rpc(
                self.country, self.did, "get_camera_list"
            )
        )
        cameras = [
            CameraInfo.from_dict(item)
            for item in (result if isinstance(result, list) else [])
            if isinstance(item, dict) and item.get("mac")
        ]
        if not cameras:
            raise XiaomiCloudError(f"get_camera_list via cloud returned {result!r}")
        return cameras

    async def async_last_event(self, key: str) -> tuple[dict[str, Any] | None, Any]:
        since = int(time.time()) - EVENT_LOOKBACK_DAYS * 86400
        return await self._async_call(
            lambda cloud: cloud.async_last_event(self.country, self.did, since, key)
        )

    async def async_event_times(self, key: str) -> list[int]:
        since = int(time.time()) - EVENT_LOOKBACK_DAYS * 86400
        return await self._async_call(
            lambda cloud: cloud.async_event_times(self.country, self.did, since, key)
        )

    async def async_clips(self, since: int) -> list[Clip]:
        return await self._async_call(
            lambda cloud: cloud.async_clips(self.country, self.did, since)
        )

    async def async_people(self, names: list[str]) -> set[str]:
        return await self._async_call(
            lambda cloud: cloud.async_people(self.country, self.did, names)
        )

    async def async_rpc(self, method: str, params: list[Any]) -> Any:
        return await self._async_call(
            lambda cloud: cloud.async_device_rpc(self.country, self.did, method, params)
        )

    async def async_file(self, name: str) -> bytes:
        return await self._async_call(
            lambda cloud: cloud.async_file(self.country, self.did, name)
        )

    async def async_p2p_probe(self) -> dict[str, Any]:
        return await self._async_call(
            lambda cloud: cloud.async_p2p_probe(self.country, self.did, self._passcode)
        )


class Ec2Coordinator(DataUpdateCoordinator[dict[str, CameraInfo]]):
    """Keeps the camera list, and whatever state can be had, up to date."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        gateway: MiioGateway | None,
        fallback: list[CameraInfo],
        gateway_did: str | None = None,
        cloud: CloudSource | None = None,
        gateway_name: str = "EC2",
        config_entry: ConfigEntry | None = None,
        journal: Journal | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} {host}",
            # The pace of the motion time; the gateway is asked far less often,
            # see _async_update_data.
            update_interval=timedelta(seconds=EVENT_INTERVAL)
            if gateway or cloud
            else None,
        )
        self._host = host
        self._gateway = gateway
        self._cloud = cloud
        self._fallback = {camera.slug: camera for camera in fallback}
        self._gateway_did = gateway_did
        self.gateway_name = gateway_name
        # Not before this moment is the gateway asked for its state again.
        self._state_check_at = 0.0
        # When the gateway's state was last read for real (local or cloud).
        self._last_live_at: float | None = None
        self._warned_local = False
        self._warned_cloud = False
        self._warned_event = False
        # Where the data came from last time: "local", "cloud" or "static".
        self.source = "static"
        self.names: dict[str, str] = camera_names(fallback, gateway_name)
        self.last_motion: datetime | None = None
        self.last_event: dict[str, Any] | None = None
        # Kept for the diagnostics download.
        self.last_error: str | None = None
        self.diagnosis: str | None = None
        self.cloud_error: str | None = None
        self.event_reply: Any = None
        # One of GATEWAY_STATES, or None before the first read.
        self.gateway_state: str | None = None
        self.gateway_checked: datetime | None = None
        # The gateway's last sign of life: when it was asked, and which device
        # id answered at its address, if any did.
        self._ping_at: float | None = None
        self._ping_did: int | None = None
        # What became of the streams, per camera slug.
        self.streams: dict[str, StreamHealth] = {}
        # Told when a camera has started to send video, by its slug.
        self.video_started: Callable[[str], None] | None = None
        self._low_battery: set[str] = set()
        # Hours between the battery readings a camera is asked for, 0 for none.
        # With readings the level shown is the camera's own word.
        self.battery_hours: Callable[[], int] = lambda: 0
        # The level the gateway shows for each camera, whatever is shown here.
        self.gateway_level: dict[str, int] = {}
        # The latest low battery report, whether it still matters or not.
        self.last_low_battery: datetime | None = None
        self._low_check_at = 0.0
        self.journal = journal or Journal()
        self._silent: set[str] = set()
        # Uptime and wifi signal of the gateway, as it reports them.
        self.gateway_info: dict[str, int] = {}
        self._motion_history: tuple[float, dict[str, Any]] | None = None
        self.settings = GatewaySettings(self._async_rpc)

    @property
    def live(self) -> bool:
        """True when the state is real rather than a configured list."""
        return self.source != "static"

    @property
    def cloud_down(self) -> bool:
        """Whether the last question about motion got no answer."""
        return self._warned_event

    @property
    def last_person(self) -> datetime | None:
        """The last motion the cloud has recognised as a person."""
        people = self.journal.people
        return datetime.fromtimestamp(max(people), tz=UTC) if people else None

    async def _async_rpc(self, method: str, params: list[Any]) -> Any:
        """Ask the gateway, on the LAN or else through the cloud."""
        error: Exception = MiioError(f"{method}: neither a miio token nor an account")
        if self._gateway is not None:
            try:
                return await self.hass.async_add_executor_job(
                    self._gateway.call, method, params
                )
            except MiioError as err:
                error = err
        if self._cloud is None:
            raise error
        return await self._cloud.async_rpc(method, params)

    async def _async_read_settings(self, cameras: list[CameraInfo]) -> None:
        await self.settings.async_read(cameras)
        self.async_update_listeners()

    def name_for(self, slug: str) -> str:
        return self.names.get(slug, slug)

    async def _async_update_data(self) -> dict[str, CameraInfo]:
        # `data` is None until the first read.
        if self.data is None or time.monotonic() >= self._state_check_at:
            cameras = await self._async_read_state()
        else:
            cameras = self.data
        if self._cloud is not None:
            await self._async_last_motion()
            if time.monotonic() >= self._low_check_at:
                self._low_check_at = time.monotonic() + LOW_BATTERY_INTERVAL
                cameras = await self._async_low_battery(cameras)
        self._check_silence(cameras)
        return cameras

    def _note(self, text: str) -> None:
        """Worth knowing later: into the log, and into the diary."""
        _LOGGER.info(text)
        self.journal.add(text)

    # -- signs of life --------------------------------------------------------

    def _heard(self, slug: str, moment: datetime) -> None:
        """The camera did something at this moment, so it was alive."""
        before = self.journal.heard.get(slug)
        if before is None or moment > before:
            self.journal.heard[slug] = moment
            self.journal.save()

    @callback
    def async_heard(self, slug: str) -> None:
        """The camera has just answered."""
        self._heard(slug, dt_util.utcnow())

    @callback
    def async_camera_answered(
        self, slug: str, answer: Any = None, took: tuple[float, int] | None = None
    ) -> None:
        """The camera has just said how it is, in answer to `get_camera_prop`.

        The list of the gateway shows what a camera told it at some earlier time,
        the battery level up to hours ago. This comes from the camera now, and the
        gateway takes it over into its list. `took` is how many seconds the camera
        needed to answer, and at which attempt.
        """
        self._heard(slug, dt_util.utcnow())
        before = (self.data or {}).get(slug)
        raw = answer[0] if isinstance(answer, list) and answer else answer
        if before is None or not isinstance(raw, dict):
            return
        # The answer names neither the camera nor everything the list has.
        told = {key: value for key, value in raw.items() if value is not None}
        camera = CameraInfo.from_dict(
            {**asdict(before), **told, "mac": before.mac, "name": before.name}
        )
        if _as_level(raw.get("battery")) is None:
            return  # not the answer of a camera
        self._log_changes({slug: camera}, asked=True, took=took)
        # Only what this answer says itself: the rest of `camera` is older.
        level = _as_level(raw.get("wifi"))
        if took is not None and took[0] < AWAKE_ANSWER and level is not None:
            self.journal.signals[slug] = (level, dt_util.utcnow())
            self.journal.save()
        self.data[slug] = camera
        self.async_update_listeners()

    def signal(self, camera: CameraInfo) -> tuple[int | None, datetime | None]:
        """The Wi-Fi level to show for a camera, and when it was told.

        A camera that is woken only to be asked reports a better signal than the
        one it has while it sends video: seen at a camera that said "weak" each
        time it was watched and "strong" in between. So what counts is what it
        said while it was awake. Until it has, there is only what it last
        reported, asleep or not: to the question, or in the list of the gateway.
        """
        if (kept := self.journal.signals.get(camera.slug)) is not None:
            return kept
        for item in reversed(self.journal.readings.get(camera.slug, ())):
            if item[3] is not None:
                return camera.wifi, dt_util.parse_datetime(item[0])
        return camera.wifi, None

    def last_answer(self, slug: str) -> dict[str, Any]:
        """How the camera answered when it was last asked itself.

        Empty when it has not been asked, or left the last question unanswered.
        A camera that is asleep needs a second or two, one that is sending video
        a tenth of that. More, or an answer only at the second or third attempt,
        says that the camera and its gateway hear each other badly.
        """
        item = self.journal.last_asked(slug)
        if item is None or item[4] != CAMERA or len(item) < 7:
            return {}
        return {
            "seconds": item[5],
            "attempt": item[6],
            "asked_at": dt_util.parse_datetime(item[0]),
        }

    def last_known(self, slug: str) -> str:
        """What a camera last said, for when it has gone silent."""
        parts = []
        if heard := _local(self.last_heard(slug)):
            parts.append(f"last sign of life {heard}")
        camera = (self.data or {}).get(slug)
        if camera is not None and camera.battery is not None:
            asked = _local(self.battery(slug).asked_at)
            parts.append(
                f"battery {camera.battery} % "
                + (
                    f"(the camera said so {asked})"
                    if asked
                    else "(as the gateway had it, possibly hours old)"
                )
            )
            if camera.charging is not None:
                parts.append("on its charger" if camera.charging else "not charging")
            if (level := self.signal(camera)[0]) is not None:
                strength = WIFI_STRENGTH.get(level, "unknown")
                parts.append(f"Wi-Fi {strength} (level {level})")
        # The event history belongs to the gateway, not to one of its cameras.
        if len(self.data or {}) == 1 and self.last_motion:
            parts.append(f"last motion {_local(self.last_motion)}")
        if (health := self.streams.get(slug)) and health.opened_at:
            parts.append(f"last video {_local(health.opened_at)}")
        return ", ".join(parts)

    def last_heard(self, slug: str, cameras: int | None = None) -> datetime | None:
        """When the camera last showed a sign of life of its own.

        The gateway does not say when it last heard from a camera; it goes on
        reporting the last battery level it got. So this is the latest of what
        only a living camera causes: video, motion, a value that changed.
        """
        moments = [self.journal.heard.get(slug)]
        # The event history belongs to the gateway, not to one of its cameras.
        if (len(self.data or {}) if cameras is None else cameras) == 1:
            moments.append(self.last_motion)
        return max((moment for moment in moments if moment), default=None)

    def is_silent(self, slug: str) -> bool:
        heard = self.last_heard(slug)
        return heard is not None and dt_util.utcnow() - heard > timedelta(
            hours=SILENT_HOURS
        )

    def _check_silence(self, cameras: dict[str, CameraInfo]) -> None:
        """Warn once about a camera nobody has heard from."""
        for slug, camera in cameras.items():
            heard = self.last_heard(slug, len(cameras))
            if heard is None or self.gateway_state == GATEWAY_OFFLINE:
                continue
            silence = dt_util.utcnow() - heard
            if silence <= timedelta(hours=SILENT_HOURS):
                if slug in self._silent:
                    self._silent.discard(slug)
                    self._note(f"{self.name_for(slug)}: heard from again")
            elif slug not in self._silent:
                self._silent.add(slug)
                text = (
                    f"{self.name_for(slug)}: not heard from since {_local(heard)}. It "
                    "is off, discharged or without a connection to the gateway; the "
                    f"battery level ({camera.battery} %) is the last one it reported"
                )
                _LOGGER.warning(text)
                self.journal.add(text)

    async def async_motion_history(self) -> dict[str, Any] | None:
        """For the diagnostics: on which days the camera was there at all."""
        if self._cloud is None:
            return None
        if self._motion_history is not None:
            read_at, history = self._motion_history
            if time.monotonic() - read_at < HISTORY_TTL:
                return history
        try:
            times = await self._cloud.async_event_times("motion")
            low = await self._cloud.async_event_times("low_battery")
        except (XiaomiCloudError, ValueError) as err:
            return {"error": str(err)}
        moments, reports = (
            [
                dt_util.as_local(datetime.fromtimestamp(stamp, tz=UTC))
                for stamp in stamps or []
            ]
            for stamps in (times, low)
        )
        history = {
            "days_back": EVENT_LOOKBACK_DAYS,
            "events": len(moments),
            "per_day": dict(Counter(f"{moment:%Y-%m-%d}" for moment in moments)),
            "latest": [f"{moment:%Y-%m-%d %H:%M:%S}" for moment in moments[:50]],
            "low_battery": [f"{moment:%Y-%m-%d %H:%M:%S}" for moment in reports[:50]],
        }
        self._motion_history = (time.monotonic(), history)
        return history

    async def _async_read_state(self) -> dict[str, CameraInfo]:
        """Ask the gateway for its cameras, on the LAN or through the cloud."""
        cameras = await self._async_local()
        answers = cameras is not None or await self._async_gateway_answers()
        if cameras is None:
            cameras = await self._async_cloud_list()
        if answers:
            self._set_gateway_state(GATEWAY_ONLINE)
        elif cameras is not None:
            self._set_gateway_state(GATEWAY_CLOUD_ONLY)
        else:
            self._set_gateway_state(GATEWAY_OFFLINE)
        if (
            cameras is None
            and self._last_live_at is not None
            and (time.monotonic() - self._last_live_at < STALE_GRACE)
        ):
            # A short outage: the battery level does not change in a few
            # minutes, so keep showing the last reading rather than flapping
            # every sensor to unavailable.
            self._state_check_at = time.monotonic() + STATE_RETRY_INTERVAL
            return self.data
        if cameras is not None:
            self._last_live_at = time.monotonic()
            self._state_check_at = self._last_live_at + STATE_INTERVAL
        else:
            if not self._fallback:
                raise UpdateFailed(
                    "The gateway did not list its cameras, locally "
                    f"({self.diagnosis or self.last_error or 'no token'}) or "
                    f"through the cloud ({self.cloud_error or 'not available'}), "
                    "and none are configured; enter their MACs with Reconfigure"
                )
            self.source = "static"
            self._state_check_at = time.monotonic() + STATE_RETRY_INTERVAL
            cameras = list(self._fallback.values())

        # Only cameras the entry knows about get entities, but their state may
        # come from any source. Keep names stable across sources.
        found = {camera.slug: camera for camera in cameras}
        if self._fallback:
            found = {
                slug: found.get(slug, camera) for slug, camera in self._fallback.items()
            }
        self.names = camera_names(list(found.values()), self.gateway_name)
        self._log_changes(found, shown=self._prefer_camera(found))
        if self.live and self.config_entry is not None:
            # On the side: a gateway that leaves one of these questions
            # unanswered must not hold up the start.
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_read_settings(list(found.values())),
                f"{DOMAIN} settings {self.gateway_name}",
            )
        return found

    def _set_gateway_state(self, state: str) -> None:
        if state != self.gateway_state:
            self._note(
                f"{self.gateway_name} gateway: {state} (was {self.gateway_state})"
            )
        self.gateway_state = state
        self.gateway_checked = dt_util.utcnow()
        self.journal.note_offline(GATEWAY, state == GATEWAY_OFFLINE)

    def _prefer_camera(self, found: dict[str, CameraInfo]) -> dict[str, int]:
        """Show the level a camera said itself, not the one of the gateway.

        The gateway shows what a camera reported at some time, up to hours ago,
        and does not say when. A camera that is asked regularly says its level
        with a time that is known, so that is the level to show, and the gateway's
        would only put an older one in its place. The gateway's level is shown
        where there are no readings: they are turned off, the gateway can't be
        asked, or the camera has not answered yet.

        Changes `found`, and returns what the gateway showed.
        """
        shown: dict[str, int] = {}
        own = self.battery_hours() > 0
        for slug, camera in list(found.items()):
            if camera.battery is None:
                continue
            shown[slug] = self.gateway_level[slug] = camera.battery
            level = self.battery(slug).own
            if own and level is not None:
                found[slug] = replace(camera, battery=level)
        return shown

    def _log_changes(
        self,
        cameras: dict[str, CameraInfo],
        asked: bool = False,
        shown: dict[str, int] | None = None,
        took: tuple[float, int] | None = None,
    ) -> None:
        """Note every value that changed; warn once when a battery is low.

        Only two real readings are compared; a change between them can only come
        from the camera, so it is a sign of life as well. `asked` says that the
        camera has just said so itself, and `took` how long it needed for that and
        at which attempt; `shown` is what the gateway showed where that is not the
        level kept.
        """
        now = dt_util.utcnow()
        for slug, camera in cameras.items():
            before = (self.data or {}).get(slug)
            changes = []
            if before is not None and None not in (before.battery, camera.battery):
                old = asdict(before)
                changes = [
                    f"{key} {old[key]} -> {new}"
                    for key, new in asdict(camera).items()
                    if key not in ("mac", "name") and old[key] != new
                ]
            if changes:
                # The Wi-Fi level moves all day; on its own it goes to the
                # readings below, not into the diary.
                if any(not change.startswith("wifi ") for change in changes):
                    self._note(f"{self.name_for(slug)}: {', '.join(changes)}")
                self._heard(slug, now)
            if camera.battery is None:
                continue
            if self.battery(slug).read(camera.battery, camera.charging, now, asked):
                self.journal.save()
            self.journal.note_reading(
                slug,
                (shown or {}).get(slug, camera.battery),
                camera.battery_status,
                camera.wifi,
                now,
                asked=asked,
                took=took,
            )
            if camera.battery > LOW:
                self._low_battery.discard(slug)
            elif slug not in self._low_battery:
                self._low_battery.add(slug)
                _LOGGER.warning(
                    "%s: battery is down to %s %%, charge the camera",
                    self.name_for(slug),
                    camera.battery,
                )

    async def _async_gateway_answers(self) -> bool:
        """Whether the gateway itself answers at its address on the LAN."""
        now = time.monotonic()
        if self._ping_at is None or now - self._ping_at >= PING_INTERVAL:
            self._ping_did = await self.hass.async_add_executor_job(ping, self._host)
            self._ping_at = time.monotonic()
        return self._ping_did is not None and (
            self._gateway_did is None or str(self._ping_did) == str(self._gateway_did)
        )

    # -- streams --------------------------------------------------------------

    @callback
    def async_stream_event(self, event: StreamEvent) -> None:
        """Note what go2rtc says about a stream of one of our cameras."""
        slug = event.mac
        if slug not in (self.data or {}):
            return
        health = self.streams.setdefault(slug, StreamHealth())
        name = self.name_for(slug)
        now = dt_util.utcnow()
        if event.kind == "wakeup":
            health.woken(event)
            self.async_update_listeners()
            return
        if event.kind == "limit":
            # No fixed time, it depends on when the viewers close the picture.
            health.paused_until = None
            self._note(
                f"{name}: stream ended, it reached the limit of "
                f"{(event.after or 0) / 60:.0f} min; viewers are told so"
            )
            self.async_update_listeners()
            return
        if event.kind == "hold":
            health.paused_until = None
            self._note(
                f"{name}: a player came back by itself after the limit, the "
                f"camera stays off and the player is told that the time is up"
            )
            self.async_update_listeners()
            return
        if event.kind == "pause":
            health.paused_until = now + timedelta(seconds=event.after or 0)
            self._note(
                f"{name}: no video several times in a row, leaving the camera "
                f"alone for {event.after or 0:.0f} s"
            )
            self.async_update_listeners()
            return
        if event.kind == "opened":
            failures = health.opened(event, now)
            self._note(
                f"{name}: video started after {event.after or 0:.1f} s ({event.steps})"
                + (f", {failures} failed attempt(s) before" if failures else "")
            )
            self._heard(slug, now)
            # The gateway has just talked to the camera, see what it knows now.
            self._state_check_at = 0.0
            self.async_update_listeners()
            if self.video_started is not None:
                self.video_started(slug)
            return

        if (seconds := health.stopped(now)) is not None:
            self._note(f"{name}: video stopped after {seconds:.0f} s")
            self._heard(slug, now)
            self._state_check_at = 0.0
            self.async_update_listeners()
        if event.reason is not None:
            self.hass.async_create_task(
                self._async_stream_failed(event, event.reason, now),
                f"{DOMAIN} stream failure {slug}",
            )

    @callback
    def async_viewing_allowed(self, slug: str) -> None:
        """Somebody has ended the wait after the time limit or after failures."""
        if health := self.streams.get(slug):
            health.paused_until = None
        self._note(f"{self.name_for(slug)}: viewing allowed again by hand")
        self.async_update_listeners()

    @callback
    def async_viewing_renewed(self, slug: str) -> None:
        """Somebody has joined a running stream, or wants to go on watching."""
        self._note(f"{self.name_for(slug)}: time limit of the stream starts again")

    async def _async_stream_failed(
        self, event: StreamEvent, reason: Reason, noted_at: datetime
    ) -> None:
        """Look at the gateway, then record and log why a stream failed."""
        slug = event.mac
        health = self.streams[slug]
        answers = await self._async_gateway_answers()
        if health.opened_at is not None and health.opened_at > noted_at:
            return  # The next attempt has worked in the meantime.
        if answers:
            self._set_gateway_state(GATEWAY_ONLINE)
        elif self.gateway_state == GATEWAY_ONLINE:
            # Not what the last read said; have the next update look again.
            self._state_check_at = 0.0

        gateway = self._gateway_text(answers)
        reason = refine(reason, answers)
        message = describe(
            self.name_for(slug),
            reason,
            event,
            gateway=gateway,
            camera=self._camera_text(slug),
        )
        self.journal.add(
            f"{self.name_for(slug)}: {reason.value}, gateway {gateway}: {event.error}"
        )
        if health.failed(event, reason, gateway, noted_at):
            _LOGGER.warning(message)
        else:
            _LOGGER.debug("%s (attempt %d)", message, health.failures)
        self.async_update_listeners()

    def _gateway_text(self, answers: bool) -> str:
        if answers:
            return f"online at {self._host}"
        if self._ping_did is not None:
            return f"another device now answers at {self._host}"
        text = f"does not answer at {self._host}"
        return f"{text}, cloud says: {self.cloud_error}" if self.cloud_error else text

    def _camera_text(self, slug: str) -> str:
        camera = self.data[slug]
        parts = ["battery unknown"]
        if camera.battery is not None:
            # An old value, possibly: a flat camera reports no new one.
            parts = [f"battery {camera.battery} % when it last reported"]
        if heard := _local(self.last_heard(slug)):
            parts.append(f"last sign of life {heard}")
        # The event history belongs to the gateway, not to one of its cameras.
        if len(self.data) == 1 and self.last_motion:
            parts.append(f"last motion {_local(self.last_motion)}")
        if opened := _local(self.streams[slug].opened_at):
            parts.append(f"last video {opened}")
        else:
            parts.append("no video since Home Assistant started")
        return ", ".join(parts)

    def stream_attributes(self, slug: str) -> dict[str, Any]:
        """The stream record of one camera, for its sensor and diagnostics."""
        health = self.streams.get(slug) or StreamHealth()
        problem, advice = explain(health.state)
        return {
            "status": health.state,
            "problem": problem,
            "advice": advice,
            "gateway": health.gateway or None,
            "error": health.error or None,
            "wake_up_call": health.wakeup or None,
            "gateway_messages": health.messages or None,
            "steps": health.steps or None,
            "failed_attempts": health.failures,
            "next_attempt_after": _local(health.paused_until),
            "last_failure": _local(health.failed_at),
            "last_video": _local(health.opened_at),
            "wake_seconds": health.wake_seconds,
        }

    async def _async_local(self) -> list[CameraInfo] | None:
        if self._gateway is None:
            return None
        try:
            cameras = await self.hass.async_add_executor_job(self._gateway.camera_list)
        except MiioError as err:
            self.last_error = str(err)
            if not self._warned_local:
                # Once per outage: a few extra packets to find out WHY, so the
                # log says more than "no response". An address where nothing
                # answers needs no more of them; they only delay the start.
                await self._async_gateway_answers()
                if self._ping_did is None:
                    self.diagnosis = unreachable(self._host)
                else:
                    self.diagnosis = await self.hass.async_add_executor_job(
                        self._gateway.diagnose, self._gateway_did
                    )
                _LOGGER.warning(
                    "%s gateway did not answer get_camera_list on the LAN (%s); "
                    "using the cloud instead and trying the LAN again at the next "
                    "read. Diagnosis: %s",
                    self.gateway_name,
                    err,
                    self.diagnosis,
                )
                self._warned_local = True
            return None
        if self._warned_local:
            _LOGGER.info(
                "%s gateway answers get_camera_list on the LAN again", self.gateway_name
            )
        self._warned_local = False
        self.last_error = self.diagnosis = None
        # The cloud is not asked any more, so its last word is history.
        self.cloud_error = None
        self.source = "local"
        await self._async_gateway_info()
        return cameras

    async def _async_gateway_info(self) -> None:
        """Read the gateway's uptime and signal; note it when it restarted."""
        assert self._gateway is not None
        try:
            info = await self.hass.async_add_executor_job(self._gateway.info)
            uptime = int(info["life"])
        except (MiioError, KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("No usable miIO.info: %s", err)
            return
        self.gateway_info = {"uptime_hours": uptime // 3600}
        access_point = info.get("ap")
        if isinstance(access_point, dict) and "rssi" in access_point:
            self.gateway_info["wifi_rssi"] = access_point["rssi"]

        # The gateway counts its uptime a little too fast (seen: 0.7 %), so the
        # start worked out from it moves back by minutes a day. The first one is
        # the nearest, and it is kept until the gateway starts anew.
        now = dt_util.utcnow()
        boot = now - timedelta(seconds=uptime)
        before = self.journal.gateway_boot
        if before is not None and before > now:
            # Noted while the clock here was wrong; it says nothing.
            before = None
        elif before is not None and boot - before <= BOOT_JITTER:
            return
        if before is not None:
            self._note(
                f"{self.gateway_name} gateway: restarted at "
                f"{dt_util.as_local(boot):%Y-%m-%d %H:%M:%S}"
            )
        self.journal.gateway_boot = boot
        self.journal.save()

    async def _async_cloud_list(self) -> list[CameraInfo] | None:
        if self._cloud is None:
            return None
        try:
            cameras = await self._cloud.async_camera_list()
        except XiaomiCloudError as err:
            self.cloud_error = str(err)
            if not self._warned_cloud:
                _LOGGER.warning(
                    "%s gateway: the cloud could not list its cameras either: %s; "
                    "keeping the last reading, if any, for up to %d min, then the "
                    "sensors go unavailable",
                    self.gateway_name,
                    err,
                    STALE_GRACE // 60,
                )
                self._warned_cloud = True
            return None
        if self._warned_cloud:
            _LOGGER.info(
                "%s gateway: the cloud lists its cameras again", self.gateway_name
            )
        self._warned_cloud = False
        self.cloud_error = None
        self.source = "cloud"
        return cameras

    async def async_p2p_probe(self) -> dict[str, Any] | None:
        """For the diagnostics: does the cloud issue P2P credentials at all?"""
        if self._cloud is None:
            return None
        try:
            return await self._cloud.async_p2p_probe()
        except (XiaomiCloudError, ValueError) as err:
            return {"error": str(err)}

    def battery(self, slug: str) -> BatteryRecord:
        """What is known about the battery beyond the level."""
        return self.journal.batteries.setdefault(slug, BatteryRecord())

    def battery_outdated(self, slug: str) -> bool:
        """Whether the level shown is most likely an old one."""
        now = dt_util.utcnow()
        if self.journal.answers.get(slug) is False:
            return True  # the camera does not answer, so nobody has confirmed it
        record = self.battery(slug)
        hours = self.battery_hours()
        # Its own word is shown, and it has missed a few readings.
        if (
            hours
            and record.own is not None
            and record.asked_at is not None
            and now - record.asked_at > timedelta(hours=3 * hours)
        ):
            return True
        return self.is_silent(slug) or record.outdated(now)

    async def _async_low_battery(
        self, cameras: dict[str, CameraInfo]
    ) -> dict[str, CameraInfo]:
        """See whether a camera has reported a low battery.

        It is the only thing a camera says about its battery at once, and the
        level can be hours or weeks behind. Returns the state of the cameras,
        which is read again if there is a new report.
        """
        assert self._cloud is not None
        try:
            event, _reply = await self._cloud.async_last_event("low_battery")
            moment = (
                datetime.fromtimestamp(int(event["time"]), tz=UTC) if event else None
            )
        except (
            XiaomiCloudError,
            KeyError,
            TypeError,
            ValueError,
            OSError,
            OverflowError,
        ) as err:
            # Motion comes from the same place and says so when that is down.
            _LOGGER.debug("Could not read the low battery reports: %s", err)
            return cameras
        self.last_low_battery = moment
        seen = self.journal.low_seen
        if seen is not None and (moment is None or moment <= seen):
            return cameras
        self.journal.low_seen = moment or dt_util.utcnow()
        self.journal.save()
        if seen is None or moment is None:
            return cameras  # from before anybody was watching for it
        if len(cameras) != 1:
            # The report belongs to the gateway, and does not name the camera.
            text = (
                f"{self.gateway_name} gateway: one of its cameras reported a low "
                f"battery at {_local(moment)}"
            )
            _LOGGER.warning(text)
            self.journal.add(text)
            return cameras
        # On the charger there is no need to worry, so be sure about that.
        cameras = await self._async_read_state()
        slug, camera = next(iter(cameras.items()))
        self._heard(slug, moment)
        record = self.battery(slug)
        if not record.reported_low(moment):
            return cameras
        text = f"{self.name_for(slug)}: reported a low battery at {_local(moment)}"
        if record.outdated(dt_util.utcnow()):
            text += f"; the level shown ({camera.battery} %) is an old one"
        _LOGGER.warning("%s. Charge the camera", text)
        self.journal.add(text)
        return cameras

    async def _async_last_motion(self) -> None:
        assert self._cloud is not None
        try:
            event, reply = await self._cloud.async_last_event("motion")
        except XiaomiCloudError as err:
            self.event_reply = str(err)
            if not self._warned_event:
                _LOGGER.warning("Could not read the motion events: %s", err)
                self._warned_event = True
            return
        self._warned_event = False
        if event is None:
            self.event_reply = str(reply)[:500]
            return
        # The full reply names the account and the recorded clip; keep only
        # what is safe to paste into a bug report.
        self.event_reply = {key: event.get(key) for key in ("key", "time")}
        try:
            moment = datetime.fromtimestamp(int(event.get("time")), tz=UTC)
        except (TypeError, ValueError, OSError, OverflowError):
            _LOGGER.debug("Motion event without a usable time: %s", self.event_reply)
            return
        self.last_motion = moment
        self.last_event = self.event_reply
