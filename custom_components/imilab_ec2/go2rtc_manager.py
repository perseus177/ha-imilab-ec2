"""Owns the patched go2rtc process.

Upstream go2rtc cannot talk to these cameras: PR #2446 adds the `mac` parameter,
the EC2 quality mapping and the `DecodeVideo` path, and it is not merged. Rather
than depend on that ever landing, this integration ships its OWN pinned build
and runs it as a subprocess -- the same approach AlexxIT's WebRTC Camera
integration takes with stock go2rtc.

Consequences, all deliberate:
  * Upstream releases cannot break us; we upgrade when we choose to.
  * No hand-built binary sitting in /addons that nobody can reproduce.
  * Works on Container/Core installs, not just HAOS where add-ons exist.

Home Assistant bundles its own *unpatched* go2rtc on 127.0.0.1:18554. Ours runs
alongside it on different ports and does not interfere.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import signal
import stat
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import aiohttp
import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_API_LISTEN,
    DEFAULT_MAX_VIEWING,
    DEFAULT_RTSP_LISTEN,
    DEFAULT_WEBRTC_LISTEN,
    DOMAIN,
    GATEWAY_MODEL,
    LINGER_SECONDS,
    QUALITY_LABELS,
    RENEW_SECONDS,
    STREAM_QUALITIES,
)
from .stream_health import is_viewer_echo, parse

_LOGGER = logging.getLogger(__name__)

# Our own release, not AlexxIT's. Pinned on purpose.
RELEASE_REPO = "perseus177/ha-imilab-ec2"
BINARY_VERSION = "1.9.14-ec2.19"
DOWNLOAD_TIMEOUT = 300
# go2rtc output kept in memory for the diagnostics download and for the
# post-mortem logged when the process dies.
OUTPUT_LINES = 400
POST_MORTEM_LINES = 20
# Anything that looks like a credential is masked before a line is kept or
# logged: the account in a stream URL, Xiaomi passTokens (V1:...),
# tokens/passwords in URLs, and the P2P id, client key and cloud signature that
# a dial URL carries. A bare true/false says whether one was issued, not what it
# is, and stays readable.
_SECRET = re.compile(
    r"(xiaomi://)[^@\s]+(?=@)"
    r"|V1:[A-Za-z0-9+/=_-]+"
    r"|(\b(?:token|pass\w*|client_private|sign|uid)=)(?!(?:true|false)\b)[^&\s]+",
    re.IGNORECASE,
)
# A failed cloud request is reported with its whole URL, and a login URL carries
# tickets and signatures under names of its own.
_URL_QUERY = re.compile(r"(https?://[^\s\"?]+)\?[^\s\"]+")
# Longest text passed on in an event; a refused login quotes a whole reply.
EVENT_TEXT_LENGTH = 600
# The network cards of the host, with their addresses, listed at every start.
# Nobody needs them, and the output ends up in public bug reports.
_NOISE = "[webrtc] interface "
# Each `xiaomi: dial` line names the gateway (did) and the key it presented
# (device_public); a line about reused credentials precedes a dial that went
# without the cloud.
_DIAL = re.compile(r"xiaomi: dial xiaomi://(?:[^@\s]*@)?[^\s?]+\?(\S+)")
_REUSE = re.compile(r"reusing P2P credentials for did=(\d+)")
# Fired with the did whenever a gateway's P2P key state changes.
SIGNAL_P2P = f"{DOMAIN}_p2p_key"
# Fired with the camera MAC when go2rtc dials a camera for a viewer.
SIGNAL_DIAL = f"{DOMAIN}_dial"
# Fired with a StreamEvent whenever a camera's stream starts, stops or fails.
SIGNAL_STREAM = f"{DOMAIN}_stream"
# A viewer going away mid-write is not a fault of anything here.
_CLIENT_GONE = ("broken pipe", "connection reset by peer")


def redact(line: str) -> str:
    """Mask credentials in one line of go2rtc output."""
    line = _URL_QUERY.sub(r"\1?***", line)
    return _SECRET.sub(lambda m: (m.group(1) or m.group(2) or "") + "***", line)


# Go builds are static (CGO_ENABLED=0), so one binary per arch runs on both
# glibc and the musl/Alpine that the HA core container uses.
ARCH_MAP = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
    "armv7l": "armv7",
}

RESTART_BACKOFF = (1, 2, 5, 10, 30, 60)
# How long a leftover go2rtc gets to exit before it is killed.
LEFTOVER_GRACE = 5.0


def _leftovers(base_dir: Path, proc: Path = Path("/proc")) -> list[int]:
    """Processes running a go2rtc of ours that nobody looks after any more.

    One stays behind when Home Assistant is killed rather than shut down. Only
    a program that lives in our own directory is ever matched.
    """
    # The kernel reports the real path, whatever links the config dir goes through.
    ours = f"{os.path.realpath(base_dir)}{os.sep}go2rtc-"
    found = []
    for entry in proc.glob("[0-9]*"):
        try:
            if os.readlink(entry / "exe").startswith(ours):
                found.append(int(entry.name))
        except OSError:
            continue  # gone meanwhile, or not ours to look at
    return found


def _stop_leftovers(base_dir: Path) -> None:
    """End them, so that their ports are free. Blocking."""
    pids = _leftovers(base_dir)
    if not pids:
        return
    _LOGGER.warning(
        "Stopping go2rtc left behind by an earlier Home Assistant (pid %s)",
        ", ".join(map(str, pids)),
    )
    for sig, grace in ((signal.SIGTERM, LEFTOVER_GRACE), (signal.SIGKILL, 1.0)):
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        deadline = time.monotonic() + grace
        while pids and time.monotonic() < deadline:
            time.sleep(0.1)
            pids = _leftovers(base_dir)
        if not pids:
            return


def _human(seconds: float) -> str:
    """Seconds as `1d 2h 03m` for the log."""
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {rest % 60:02d}s"


def shared_options(hass: HomeAssistant, entry: ConfigEntry) -> Mapping[str, Any]:
    """The options for go2rtc, which all gateways share.

    They are kept with every gateway. One without any was added later, or has been
    there since before they were copied.
    """
    for candidate in (entry, *hass.config_entries.async_entries(DOMAIN)):
        if candidate.options:
            return candidate.options
    return {}


class Go2rtcError(Exception):
    """Raised when the streaming backend cannot be prepared or started."""


class CardBusy(Go2rtcError):
    """The gateway is doing something else than reading its SD card."""

    def __init__(self, message: str, *, watched: bool) -> None:
        super().__init__(message)
        # Somebody watches the camera; that can take a while.
        self.watched = watched


@dataclass(frozen=True)
class StreamSpec:
    """One go2rtc stream: a camera at one quality."""

    name: str
    label: str
    url: str


def build_streams(
    user_id: str, gateway_host: str, gateway_did: int, cameras: list, region: str = ""
) -> list[StreamSpec]:
    """Build the go2rtc stream list for every camera at every quality.

    Stream names are `<slug>`, `<slug>_fluent`, `<slug>_low`. They are stable
    and externally visible: an M3U playlist consumed by Kodi points straight at
    them, so renaming a stream breaks somebody's TV. Treat these as an API.
    """
    streams: list[StreamSpec] = []
    for camera in cameras:
        for suffix, subtype in STREAM_QUALITIES.items():
            streams.append(
                StreamSpec(
                    name=f"{camera.slug}{suffix}",
                    label=f"{camera.name} {QUALITY_LABELS[suffix]}".strip(),
                    url=(
                        f"xiaomi://{user_id}:{region}@{gateway_host}"
                        f"?did={gateway_did}"
                        f"&model={GATEWAY_MODEL}"
                        f"&mac={camera.mac}"
                        f"&subtype={subtype}"
                    ),
                )
            )
    return streams


class Go2rtcManager:
    """Downloads, configures and supervises the patched go2rtc binary."""

    def __init__(self, hass: HomeAssistant, base_dir: Path) -> None:
        self._hass = hass
        self._base_dir = base_dir
        self._process: asyncio.subprocess.Process | None = None
        self._supervisor: asyncio.Task | None = None
        self._stopping = False
        self._lock = asyncio.Lock()
        # Two gateways are set up at the same time and need the same file.
        self._download_lock = asyncio.Lock()
        # Called when go2rtc reports the cloud refused it. Set by the entry
        # setup so a rotated token can be renewed without user involvement.
        self.on_auth_failure: Callable[[], Awaitable[None]] | None = None
        self.api_listen = DEFAULT_API_LISTEN
        self.rtsp_listen = DEFAULT_RTSP_LISTEN
        self.webrtc_listen = DEFAULT_WEBRTC_LISTEN
        # Minutes one stream may run, 0 for no limit.
        self.max_viewing = DEFAULT_MAX_VIEWING
        self.output: deque[str] = deque(maxlen=OUTPUT_LINES)
        self.restarts = 0
        self.last_exit_code: int | None = None
        # Per gateway did: the P2P key it currently presents and how long it
        # has, so the key's lifetime can be read off the log and a sensor.
        # The cloud signs our client key against this device key, and the
        # signature stays usable until the key changes -- which is how long
        # the cameras survive without internet.
        self.p2p: dict[str, dict[str, Any]] = {}
        self._reuse_pending: set[str] = set()
        # Accounts, passcodes and the time limit in the config as last written,
        # and as the running process read them at start. go2rtc takes them only
        # from its config at start, so a change needs a restart; streams it
        # takes live.
        self._config_access: tuple[Any, ...] = ()
        self._running_access: tuple[Any, ...] = ()

    @property
    def pid(self) -> int | None:
        """The running process, or None."""
        process = self._process
        if process is None or process.returncode is not None:
            return None
        return process.pid

    # -- paths ----------------------------------------------------------------

    @property
    def binary_path(self) -> Path:
        return self._base_dir / f"go2rtc-{BINARY_VERSION}-{self._arch()}"

    @property
    def config_path(self) -> Path:
        return self._base_dir / "go2rtc.yaml"

    @staticmethod
    def _arch() -> str:
        machine = platform.machine().lower()
        if machine not in ARCH_MAP:
            raise Go2rtcError(f"unsupported architecture: {machine}")
        return ARCH_MAP[machine]

    def rtsp_url(self, stream: str, host: str) -> str:
        """RTSP URL for a stream, as seen from `host`."""
        port = self.rtsp_listen.rsplit(":", 1)[-1] or "8554"
        return f"rtsp://{host}:{port}/{stream}"

    # -- binary ---------------------------------------------------------------

    async def async_ensure_binary(self) -> None:
        """Download the pinned binary if it is not already on disk.

        The download is checked against the `.sha256` published alongside it.
        This is an executable we are about to run, so a mismatch is fatal --
        never fall back to running it anyway.
        """
        async with self._download_lock:
            await self._async_ensure_binary()

    async def _async_ensure_binary(self) -> None:
        if await self._hass.async_add_executor_job(self.binary_path.is_file):
            return

        arch = self._arch()
        base = (
            f"https://github.com/{RELEASE_REPO}/releases/download/"
            f"go2rtc-{BINARY_VERSION}/go2rtc-{arch}"
        )
        _LOGGER.info("Downloading go2rtc %s (%s)", BINARY_VERSION, arch)

        payload = await self._async_fetch(base)
        expected = await self._async_expected_digest(f"{base}.sha256")
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected:
            raise Go2rtcError(
                f"checksum mismatch for go2rtc-{arch}: "
                f"expected {expected}, got {actual}"
            )

        await self._hass.async_add_executor_job(
            self._write_binary,
            self.binary_path.with_suffix(".part"),
            self.binary_path,
            payload,
        )
        _LOGGER.info(
            "go2rtc %s installed (%d bytes, sha256 verified)",
            BINARY_VERSION,
            len(payload),
        )

    async def _async_fetch(self, url: str) -> bytes:
        session = async_get_clientsession(self._hass)
        try:
            timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
            async with session.get(url, timeout=timeout) as response:
                if response.status != 200:
                    raise Go2rtcError(
                        f"download failed: HTTP {response.status} for {url}"
                    )
                return await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise Go2rtcError(
                f"download failed: {str(err) or type(err).__name__}"
            ) from err

    async def _async_expected_digest(self, url: str) -> str:
        """Read the published `sha256sum` line and return just the digest."""
        raw = await self._async_fetch(url)
        text = raw.decode("utf-8", "replace").strip()
        digest = text.split()[0] if text else ""
        if len(digest) != 64:
            raise Go2rtcError(f"unusable checksum file at {url}")
        return digest.lower()

    def _write_binary(self, tmp_path: Path, final_path: Path, payload: bytes) -> None:
        """Write then rename, so a half-download never looks installed."""
        final_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(payload)
        tmp_path.chmod(tmp_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        os.replace(tmp_path, final_path)

    # -- config ---------------------------------------------------------------

    async def async_write_config(
        self,
        accounts: dict[str, str],
        streams: list[StreamSpec],
        passcodes: dict[str, str],
    ) -> None:
        """Render go2rtc.yaml from the entries we manage."""
        # The ports as well: the process listens where it was told at its start,
        # and with a second gateway nothing else restarts it.
        self._config_access = (
            set(accounts),
            dict(passcodes),
            self.max_viewing,
            self.api_listen,
            self.rtsp_listen,
            self.webrtc_listen,
        )
        config = {
            "api": {"listen": self.api_listen},
            "rtsp": {"listen": self.rtsp_listen},
            "webrtc": {"listen": self.webrtc_listen},
            # `debug` logs the dial URL, which is useful. `trace` would also log
            # the devices' miio tokens -- never default to it.
            # `streams` logs when each stream starts and stops, which is how
            # long the camera was kept awake -- the first thing to know when
            # its battery drains. The rest say which viewer connected and why
            # it could not play the video; that goes to the diagnostics.
            "log": {
                "level": "info",
                "xiaomi": "debug",
                "streams": "debug",
                "rtsp": "debug",
                "webrtc": "debug",
                "mp4": "debug",
            },
            "xiaomi": accounts,
            # By gateway did. Not in the stream URLs: go2rtc logs those and
            # lists them in its API.
            "xiaomi_passcode": passcodes,
            # In seconds. Only the cameras that run on a battery obey these.
            "xiaomi_battery": {
                "linger": LINGER_SECONDS,
                "max": self.max_viewing * 60,
                # How often to fetch what a connection needs, so that the
                # cameras still open when the internet goes down.
                "renew": RENEW_SECONDS,
                # Of the picture that says the time is up. English if there is
                # none in this language.
                "language": self._hass.config.language.split("-")[0],
            },
            "streams": {spec.name: spec.url for spec in streams},
        }
        await self._hass.async_add_executor_job(self._dump_config, config)

    def _dump_config(self, config: dict) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        # The file holds the account passToken, so keep it owner-readable only.
        self.config_path.write_text(
            yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        self.config_path.chmod(0o600)

    # -- process --------------------------------------------------------------

    async def async_start(self) -> None:
        """Start go2rtc and keep it running."""
        async with self._lock:
            if self._process is not None and self._process.returncode is None:
                return
            self._stopping = False
            # Ours is not running, so whatever is there has been left behind.
            await self._hass.async_add_executor_job(_stop_leftovers, self._base_dir)
            await self._async_spawn()
            if self._supervisor is None or self._supervisor.done():
                self._supervisor = self._hass.async_create_background_task(
                    self._async_supervise(), "imilab_ec2_go2rtc_supervisor"
                )

    async def _async_spawn(self) -> None:
        try:
            self._process = await asyncio.create_subprocess_exec(
                str(self.binary_path),
                "-config",
                str(self.config_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as err:
            # The most likely cause is /config mounted noexec. Say so, because
            # the raw errno sends people looking in the wrong place.
            raise Go2rtcError(
                f"cannot execute {self.binary_path}: {err}. "
                "If this is a permission error, check that the config directory "
                "is not mounted noexec."
            ) from err
        self._running_access = self._config_access
        _LOGGER.info("go2rtc started (pid %s)", self._process.pid)

    async def async_apply(self, streams: list[StreamSpec]) -> None:
        """Make the running process serve what the config now says.

        go2rtc reads its config only at start. A gateway added while it runs
        used to end up in the file and nowhere else: Home Assistant asked for
        a stream the process had never heard of, and the camera never dialled.
        Streams are added and removed live through the API, so the cameras
        already streaming are not interrupted; a new account or passcode can
        only be read at start, so that case restarts the process.
        """
        if self.pid is None:
            return  # async_start will read the file
        if self._config_access != self._running_access:
            _LOGGER.info("go2rtc restarting to pick up a changed account or limit")
            await self.async_stop()
            await self.async_start()
            return
        await self._async_sync_streams(streams)

    async def _async_sync_streams(self, streams: list[StreamSpec]) -> None:
        port = self.api_listen.rsplit(":", 1)[-1]
        base = f"http://127.0.0.1:{port}/api/streams"
        session = async_get_clientsession(self._hass)
        timeout = aiohttp.ClientTimeout(total=10)
        wanted = {spec.name: spec.url for spec in streams}
        try:
            async with session.get(base, timeout=timeout) as response:
                current = (
                    await response.json(content_type=None)
                    if response.status == 200
                    else {}
                )
            if not isinstance(current, dict):
                current = {}
            for name, url in wanted.items():
                producers = (current.get(name) or {}).get("producers") or []
                if any(isinstance(p, dict) and p.get("url") == url for p in producers):
                    continue
                async with session.put(
                    base, params={"name": name, "src": url}, timeout=timeout
                ):
                    pass
                _LOGGER.info("go2rtc: stream %s added", name)
            for name in set(current) - set(wanted):
                async with session.delete(base, params={"src": name}, timeout=timeout):
                    pass
                _LOGGER.info("go2rtc: stream %s removed", name)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise Go2rtcError(f"go2rtc API: {err}") from err

    async def _async_supervise(self) -> None:
        """Restart go2rtc if it dies, with backoff, until we ask it to stop."""
        attempt = 0
        while not self._stopping:
            process = self._process
            if process is None:
                return
            await self._async_drain(process)
            code = await process.wait()
            if self._stopping:
                return
            delay = RESTART_BACKOFF[min(attempt, len(RESTART_BACKOFF) - 1)]
            self.last_exit_code = code
            self.restarts += 1
            _LOGGER.warning(
                "go2rtc exited with code %s, restarting in %ss. Its last output:\n%s",
                code,
                delay,
                "\n".join(list(self.output)[-POST_MORTEM_LINES:]) or "(none)",
            )
            await asyncio.sleep(delay)
            attempt += 1
            try:
                await self._async_spawn()
            except Go2rtcError as err:
                _LOGGER.error("go2rtc restart failed: %s", err)
                return

    async def _async_drain(self, process: asyncio.subprocess.Process) -> None:
        """Forward go2rtc output into the HA log, watching for a dead token.

        go2rtc fetches P2P keys from the cloud on every single connection, so a
        rotated account token shows up here as `401 Unauthorized` the instant
        somebody opens a camera. That is the earliest signal available, and it
        is what lets the token be renewed before anyone reports "the cameras
        stopped working".
        """
        if process.stdout is None:
            return
        async for raw in process.stdout:
            raw_line = raw.decode("utf-8", "replace").rstrip()
            if not raw_line or _NOISE in raw_line:
                continue
            self._track_p2p(raw_line)
            event = parse(raw_line)
            if event is not None:
                event = replace(
                    event,
                    error=redact(event.error)[:EVENT_TEXT_LENGTH],
                    wakeup=redact(event.wakeup)[:EVENT_TEXT_LENGTH],
                    messages=redact(event.messages)[:EVENT_TEXT_LENGTH],
                    steps=event.steps[:EVENT_TEXT_LENGTH],
                )
                async_dispatcher_send(self._hass, SIGNAL_STREAM, event)
            line = redact(raw_line)
            # go2rtc prints only the time of day; the kept lines span days.
            self.output.append(f"{dt_util.now():%Y-%m-%d} {line}")
            if "401" in line and "nauthorized" in line:
                _LOGGER.warning("go2rtc: Xiaomi cloud refused the account: %s", line)
                if self.on_auth_failure is not None:
                    self._hass.async_create_task(self.on_auth_failure())
            elif (
                # The coordinator puts a stream failure into words, once, with
                # the state of the gateway and of the camera.
                event is not None
                or is_viewer_echo(line)
                or any(reason in line for reason in _CLIENT_GONE)
                or (" DBG " in line and "codecs not matched" not in line)
            ):
                _LOGGER.debug("go2rtc: %s", line)
            elif " ERR " in line or " WRN " in line or "error" in line:
                _LOGGER.warning("go2rtc: %s", line)
            else:
                _LOGGER.debug("go2rtc: %s", line)

    def _track_p2p(self, line: str) -> None:
        """Follow each gateway's P2P key across dials.

        A key change is only ever noticed at the next connection, so the
        previous key's lifetime is known as a range: at least until it was
        last seen, at most until the new one appeared.
        """
        if match := _REUSE.search(line):
            self._reuse_pending.add(match.group(1))
            return
        match = _DIAL.search(line)
        if match is None:
            return
        query = parse_qs(match.group(1))
        did = (query.get("did") or [""])[0]
        key = (query.get("device_public") or [""])[0]
        mac = (query.get("mac") or [""])[0]
        if mac:
            async_dispatcher_send(self._hass, SIGNAL_DIAL, mac)
        if not did or not key:
            return

        now = dt_util.utcnow()
        cached = did in self._reuse_pending
        self._reuse_pending.discard(did)
        fingerprint = key[:12]
        state = self.p2p.get(did)

        if state is None:
            _LOGGER.info("Gateway %s: P2P key %s first seen", did, fingerprint)
            state = {
                "key": fingerprint,
                "since": now,
                "connections": 0,
                "cached_connections": 0,
                "rotations": 0,
                "previous_lifetime_min": None,
                "previous_lifetime_max": None,
            }
        elif state["key"] != fingerprint:
            at_least = (state["last_seen"] - state["since"]).total_seconds()
            at_most = (now - state["since"]).total_seconds()
            _LOGGER.info(
                "Gateway %s: P2P key rotated to %s. The previous key %s was in "
                "use for between %s and %s, over %d connection(s)",
                did,
                fingerprint,
                state["key"],
                _human(at_least),
                _human(at_most),
                state["connections"],
            )
            state = {
                "key": fingerprint,
                "since": now,
                "connections": 0,
                "cached_connections": 0,
                "rotations": state["rotations"] + 1,
                "previous_lifetime_min": at_least,
                "previous_lifetime_max": at_most,
            }

        state["last_seen"] = now
        state["connections"] += 1
        if cached:
            state["cached_connections"] += 1
        self.p2p[did] = state
        async_dispatcher_send(self._hass, SIGNAL_P2P, did)

    async def async_stop_camera(self, mac: str, *, keep_players: bool = False) -> int:
        """Stop a camera; returns how many of its streams were running.

        The viewers get a message instead. With keep_players, the camera goes on
        if external players such as Kodi are among them.
        """
        extra = {"keep": "players"} if keep_players else {}
        reply = await self._async_camera_command("stop", mac, **extra)
        return reply.get("stopped", 0)

    async def async_allow_camera(self, mac: str) -> tuple[int, int]:
        """Let a camera be opened at once, or go on for the whole time again.

        Returns how many pauses that ended, and how many running streams it
        gave their time again.
        """
        reply = await self._async_camera_command("allow", mac)
        return reply.get("allowed", 0), reply.get("renewed", 0)

    async def _async_camera_command(
        self, command: str, mac: str, **extra: str
    ) -> dict[str, int]:
        """Ask go2rtc to do something with one camera."""
        port = self.api_listen.rsplit(":", 1)[-1]
        url = f"http://127.0.0.1:{port}/api/xiaomi/{command}"
        try:
            async with async_get_clientsession(self._hass).post(
                url,
                params={"mac": mac, **extra},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status != 200:
                    raise Go2rtcError(f"go2rtc API: HTTP {response.status}")
                reply = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise Go2rtcError(f"go2rtc API: {err}") from err
        return reply if isinstance(reply, dict) else {}

    async def async_card_list(self, mac: str) -> list[tuple[int, int]]:
        """The recordings on the SD card: when they start and their seconds."""
        chunks = [chunk async for chunk in self._async_card("", {"mac": mac})]
        try:
            return [
                (int(start), int(length))
                for start, length in json.loads(b"".join(chunks))
            ]
        except (TypeError, ValueError) as err:
            raise Go2rtcError(f"go2rtc API: unexpected list: {err}") from err

    async def async_card_clip(
        self, mac: str, start: int, seconds: int
    ) -> AsyncIterator[bytes]:
        """One recording as MP4, at the pace it was recorded."""
        params = {"mac": mac, "start": str(start), "seconds": str(seconds)}
        async for chunk in self._async_card("/clip", params):
            yield chunk

    async def _async_card(
        self, path: str, params: dict[str, str]
    ) -> AsyncIterator[bytes]:
        port = self.api_listen.rsplit(":", 1)[-1]
        url = f"http://127.0.0.1:{port}/api/xiaomi/card{path}"
        try:
            async with async_get_clientsession(self._hass).get(
                url,
                params=params,
                timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=40),
            ) as response:
                if response.status != 200:
                    text = (await response.text())[:300].strip()
                    if response.status == 409:
                        raise CardBusy(text, watched="watching" in text)
                    raise Go2rtcError(text or f"HTTP {response.status}")
                async for chunk in response.content.iter_any():
                    yield chunk
        except aiohttp.ClientPayloadError as err:
            # Broken off, which is what happens when somebody opens the camera.
            raise CardBusy("the recording was broken off", watched=True) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise Go2rtcError(f"go2rtc API: {err!r}") from err

    async def async_stop(self) -> None:
        """Stop go2rtc and its supervisor."""
        self._stopping = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            self._supervisor = None
        process = self._process
        self._process = None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except TimeoutError:
            _LOGGER.warning("go2rtc did not exit, killing it")
            process.kill()
            await process.wait()
