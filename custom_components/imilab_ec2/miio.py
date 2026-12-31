"""Minimal local miio client for the EC2 gateway.

Only the read paths we need. The gateway answers `get_camera_list` with the
full state of every camera it serves -- MAC, battery, PIR, motion, wifi, night
mode -- without waking the camera. The gateway is mains powered, so polling it
costs the camera's battery nothing.

Deliberately dependency-free beyond `cryptography`, which Home Assistant
already ships (verified 48.0.0 in the core container).
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

MIIO_PORT = 54321
TIMEOUT = 6.0
# The gateway silently drops requests often enough that one timeout proves
# nothing. Measured: a retry almost always succeeds.
ATTEMPTS = 3
# A question the gateway passes on to a camera is another matter. The gateway
# keeps it until the camera has woken up, and when the next one of the same kind
# arrives before that, it counts that against the camera; at the sixth time it
# throws the camera out of its Wi-Fi, and the count starts anew only when the
# camera connects again, not when it answers (read in the firmware of the
# gateway, 3.5.5: PushCommandInVector, "unawake >5, disconnect"). A camera with a
# poor signal can take longer to wake than the wait above, and may not find its
# way back. So such a question is asked once, and the camera gets this long.
CAMERA_TIMEOUT = 15.0

# Methods the gateway does NOT implement -- it simply never answers, so a probe
# costs a full timeout. Recorded here so nobody re-discovers them the hard way:
# get_prop, get_device_prop, get_properties, get_device_list,
# get_ipc_list, get_sub_device_list, get_camera_info, get_hub_info.


class MiioError(Exception):
    """Raised when the gateway cannot be reached or refuses a call."""


class MiioNotSent(MiioError):
    """The gateway did not answer the handshake, so nothing was asked of it."""


@dataclass(frozen=True)
class Answer:
    """What a call brought, and how hard it was to get."""

    result: Any
    # Which attempt was answered, counted from 1.
    attempt: int
    # How long that attempt took, in seconds.
    seconds: float


@dataclass(frozen=True)
class CameraInfo:
    """One camera as reported by the gateway."""

    mac: str
    name: str
    battery: int | None
    battery_status: int | None
    power: int | None
    wifi: int | None
    pir: int | None
    night: bool
    event: str | None
    version: str | None
    # The hardware of the camera, as a number.
    hardver: str | None = None

    @property
    def slug(self) -> str:
        """Stable, lowercase id derived from the MAC."""
        return self.mac.lower()

    @property
    def charging(self) -> bool | None:
        """Whether the camera is on its charger; None when it does not say.

        2 on the charger and 1 on battery. Seen to change within four minutes of
        unplugging, while the level takes hours. 3 came up on a camera after six
        hours on its charger, so presumably it means that the battery is full.
        """
        return {1: False, 2: True, 3: True}.get(self.battery_status)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CameraInfo:
        """Build from one `get_camera_list` entry."""
        return cls(
            mac=str(raw.get("mac", "")).upper(),
            name=str(raw.get("name", "")) or "EC2 camera",
            battery=_as_int(raw.get("battery")),
            # `battery_status` says whether the camera is charging, see below.
            # NOTE: the meaning of `power` is not established. It stays 0 with
            # and without a charger.
            battery_status=_as_int(raw.get("battery_status")),
            power=_as_int(raw.get("power")),
            wifi=_as_int(raw.get("wifi")),
            # The motion detection: 0 is off, 1 the whole day, 2 by the clock.
            # The same number `get_alarm_config` starts with.
            pir=_as_int(raw.get("pir")),
            night=bool(raw.get("night")),
            # NOTE: unknown whether `event` is a live state or a latch of the
            # last event. Until that is settled, do not build a motion trigger
            # on it -- see the integration README.
            event=raw.get("event"),
            version=raw.get("version"),
            hardver=raw.get("hardver"),
        )


# What the gateway makes of the signal strength the camera measures and reports
# to it, read in the gateway's firmware (3.5.5, utils::GetWifiStrength): 1 from
# -50 dBm up, 2 down to -70 dBm, 3 below that. The lower the number, the better;
# 0 it never gives. The Mi Home app has pictures for 0 to 2 only, so it shows
# nothing at all where the signal is weak.
WIFI_STRENGTH = {1: "strong", 2: "medium", 3: "weak"}
# `battery_status`, which the gateway puts together from two flags of the camera
# (the same firmware, LiveChannel::HandleBatteryEvent): no charger; on the charger
# and charging; on the charger and done.
CHARGE_STATES = {1: "on_battery", 2: "charging", 3: "charged"}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def unreachable(host: str) -> str:
    """Why nothing can be read from a gateway that does not answer at all."""
    return (
        f"{host} does not answer the miio handshake on UDP {MIIO_PORT}: "
        "unreachable from Home Assistant, or not this address"
    )


def ping(host: str, tries: int = 3, timeout: float = 2.0) -> int | None:
    """The device id answering miio at `host`, or None if nothing does.

    Only the unencrypted handshake, so it works without a token and tells
    whether the gateway is there at all. It does not reach the camera.
    Blocking; call from an executor.
    """
    for _ in range(tries):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.sendto(b"\x21\x31\x00\x20" + b"\xff" * 28, (host, MIIO_PORT))
                data, _ = sock.recvfrom(4096)
        except OSError:
            continue
        if len(data) >= 16:
            return struct.unpack(">I", data[8:12])[0]
    return None


class MiioGateway:
    """Blocking miio client. Call from an executor, never from the event loop."""

    def __init__(self, host: str, token: str) -> None:
        self._host = host
        self._token = bytes.fromhex(token)
        self._key = hashlib.md5(self._token).digest()
        self._iv = hashlib.md5(self._key + self._token).digest()
        # Random start: the gateway ignores a request whose id it has seen
        # before, so a restart must not begin again at the same number.
        self._msg_id = random.randint(1, 900_000)
        self._id_lock = threading.Lock()
        # For each method: how often it was called, how many attempts went
        # unanswered, and how many calls got no answer at all. Tells a gateway
        # that drops requests from a camera that is slow to answer.
        self.calls: dict[str, list[int]] = {}

    # -- crypto ---------------------------------------------------------------

    def _encrypt(self, data: bytes) -> bytes:
        pad = 16 - len(data) % 16
        data += bytes([pad]) * pad
        enc = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).encryptor()
        return enc.update(data) + enc.finalize()

    def _decrypt(self, data: bytes) -> bytes:
        if not data:
            return b""
        dec = Cipher(algorithms.AES(self._key), modes.CBC(self._iv)).decryptor()
        out = dec.update(data) + dec.finalize()
        if out and 1 <= out[-1] <= 16:
            out = out[: -out[-1]]
        # The gateway ends its JSON with a NUL byte, which json.loads rejects.
        return out.rstrip(b"\x00")

    def _packet(self, did: int, stamp: int, payload: bytes) -> bytes:
        enc = self._encrypt(payload) if payload else b""
        header = struct.pack(">HHII", 0x2131, 32 + len(enc), 0, did) + struct.pack(
            ">I", stamp
        )
        checksum = hashlib.md5(header + self._token + enc).digest()
        return header + checksum + enc

    # -- transport ------------------------------------------------------------

    def _handshake(self, sock: socket.socket) -> tuple[int, int]:
        """Return (did, stamp).

        The handshake hands us the device id for free, which is why the config
        flow does not need to ask the user for a `did`.
        """
        sock.sendto(b"\x21\x31\x00\x20" + b"\xff" * 28, (self._host, MIIO_PORT))
        data, _ = sock.recvfrom(4096)
        if len(data) < 16:
            raise MiioError("short handshake response")
        did, stamp = struct.unpack(">II", data[8:16])
        return did, stamp

    def _call(self, method: str, params: list[Any] | None = None) -> Any:
        """Run one miio call and return the decoded `result`."""
        return self._ask(method, params).result

    def _count(self, method: str, missed: int, failed: bool) -> None:
        with self._id_lock:
            counts = self.calls.setdefault(method, [0, 0, 0])
            counts[0] += 1
            counts[1] += missed
            counts[2] += failed

    def _ask(
        self,
        method: str,
        params: list[Any] | None = None,
        *,
        once: bool = False,
        timeout: float = TIMEOUT,
    ) -> Answer:
        """Run one miio call; return its `result` and what it took to get it.

        This gateway drops requests fairly often, so a single timeout means
        nothing -- retry before believing it. It also emits duplicate handshake
        replies, which arrive as bodyless 32-byte packets; reading one of those
        as if it were the answer yields an empty payload, so they are skipped
        rather than parsed.

        With `once` the request reaches the gateway at most one time: it is
        tried again only while the gateway has not even answered the handshake.
        """
        last_error = f"{method}: no response"
        sent = 0

        for attempt in range(ATTEMPTS):
            started = time.monotonic()
            # A new id for every attempt, retries included: the gateway takes a
            # repeated id for a duplicate and never answers it.
            with self._id_lock:
                self._msg_id = msg_id = self._msg_id % 1_000_000 + 1
            try:
                data = self._exchange(msg_id, method, params, timeout)
            except MiioError as err:
                last_error = str(err)
                _LOGGER.debug(
                    "%s on %s: attempt %d/%d failed: %s",
                    method,
                    self._host,
                    attempt + 1,
                    ATTEMPTS,
                    err,
                )
                if not isinstance(err, MiioNotSent):
                    sent += 1
                    if once:
                        break
                continue

            sent += 1
            try:
                decoded = json.loads(
                    self._decrypt(data[32:]).decode("utf-8", "replace")
                )
            except (ValueError, UnicodeDecodeError):
                last_error = f"{method}: undecodable response"
                _LOGGER.debug(
                    "%s: attempt %d returned %d undecodable bytes",
                    method,
                    attempt + 1,
                    len(data) - 32,
                )
                if once:
                    break
                continue

            self._count(method, attempt, False)
            if "error" in decoded:
                raise MiioError(f"{method}: {decoded['error']}")
            return Answer(
                decoded.get("result"),
                attempt + 1,
                round(time.monotonic() - started, 2),
            )

        self._count(method, ATTEMPTS if not once else max(sent, 1), True)
        raise MiioError(f"{last_error} from {self._host}")

    def _exchange(
        self,
        msg_id: int,
        method: str,
        params: list[Any] | None,
        timeout: float = TIMEOUT,
    ) -> bytes:
        """One handshake-and-ask round trip; returns the raw reply packet.

        `timeout` is how long to wait for the answer; the handshake, which the
        gateway answers by itself, keeps the usual wait.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(TIMEOUT)
        try:
            try:
                did, stamp = self._handshake(sock)
            except (OSError, MiioError) as err:
                # Distinct from a silent reply below: no handshake means the
                # gateway is not reachable at this address at all.
                raise MiioNotSent(f"{method}: no handshake reply") from err
            _LOGGER.debug("%s: handshake from %s, did %s", method, self._host, did)
            started = time.time()
            payload = json.dumps(
                {"id": msg_id, "method": method, "params": params or []},
                separators=(",", ":"),
            ).encode()
            packet = self._packet(did, stamp + int(time.time() - started), payload)
            sock.settimeout(timeout)
            sock.sendto(packet, (self._host, MIIO_PORT))

            # Keep reading until a packet with an actual body shows up; a late
            # duplicate of the handshake reply carries none.
            deadline = time.time() + timeout
            while time.time() < deadline:
                data, _ = sock.recvfrom(65536)
                if len(data) > 32:
                    return data
                _LOGGER.debug("%s: skipping bodyless %d-byte packet", method, len(data))
            raise MiioError(f"{method}: only bodyless packets")
        except TimeoutError as err:
            # Silence here usually means "this gateway does not implement that
            # method" rather than "the gateway is down" -- it behaves the same
            # either way, so callers must not read this as unreachable.
            raise MiioError(f"{method}: no response") from err
        except OSError as err:
            raise MiioError(f"{method}: {err}") from err
        finally:
            sock.close()

    # -- public ---------------------------------------------------------------

    def handshake(self) -> int:
        """Return the gateway's device id; raises if it is unreachable."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(TIMEOUT)
        try:
            did, _ = self._handshake(sock)
        except (TimeoutError, OSError) as err:
            raise MiioError(f"no miio handshake with {self._host}") from err
        finally:
            sock.close()
        return did

    def diagnose(self, expected_did: str | int | None = None) -> str:
        """Explain why calls fail, in one sentence, for the log.

        Tells apart the three causes that all look like "no response": the
        gateway is not there, the address belongs to a different device, or the
        token is wrong. `miIO.info` is implemented by every miio device, so if
        that is silent too the method is not to blame -- the token is.
        """
        try:
            did = self.handshake()
        except MiioError:
            return unreachable(self._host)
        if expected_did is not None and str(did) != str(expected_did):
            return (
                f"{self._host} answers as device {did}, not the gateway "
                f"{expected_did}: the address now belongs to another device"
            )
        try:
            info = self.info()
        except MiioError as err:
            return (
                f"gateway {did} at {self._host} answers the handshake but not "
                f"encrypted calls, not even miIO.info ({err}): most likely the "
                "miio token is not the one this gateway uses"
            )
        return (
            f"gateway {did} at {self._host} accepts the token (firmware "
            f"{info.get('fw_ver', '?')}); only this call goes unanswered"
        )

    def call(self, method: str, params: list[Any]) -> Any:
        """Any other method; one it does not know costs the full wait."""
        return self._call(method, params)

    def ask(self, method: str, params: list[Any]) -> Answer:
        """As `call`, with the attempt that was answered and how long it took."""
        return self._ask(method, params)

    def ask_camera(self, method: str, params: list[Any]) -> Answer:
        """Ask what the gateway passes on to a camera: once, with a long wait.

        See CAMERA_TIMEOUT for why it is not repeated like the other calls.
        """
        return self._ask(method, params, once=True, timeout=CAMERA_TIMEOUT)

    def info(self) -> dict[str, Any]:
        """`miIO.info` -- firmware, uptime, wifi AP, IP, gateway MAC."""
        result = self._call("miIO.info")
        return result if isinstance(result, dict) else {}

    def camera_list(self) -> list[CameraInfo]:
        """Every camera this gateway serves.

        This is the single most useful call on the device: it yields the camera
        MAC needed to build a stream URL, plus battery and motion state, all
        locally and without waking the camera.
        """
        result = self._call("get_camera_list")
        if not isinstance(result, list):
            raise MiioError("get_camera_list returned no list")
        cameras = [
            CameraInfo.from_dict(item) for item in result if isinstance(item, dict)
        ]
        if not cameras:
            raise MiioError("gateway reports no cameras")
        return cameras
