"""What became of each attempt to open a camera, and whose fault it was.

A stream crosses three parties: the Xiaomi cloud issues the credentials, the
gateway accepts the connection, the camera sends the video. go2rtc reports a
failure of any of them in terms such as `EOF` or `i/o timeout`, which say
nothing about which one to look at. This module turns its output into a reason
that names the party.

Nothing here imports Home Assistant, so it can be tested on its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NamedTuple

# The same failure is written to the log again only after this long. A viewer
# left open retries every few seconds, and that must not fill the log.
REPEAT_WARNING = timedelta(hours=1)


class Reason(StrEnum):
    """Why a stream did not start, or stopped on its own."""

    CLOUD_UNREACHABLE = "cloud_unreachable"
    CLOUD_LOGIN = "cloud_login"
    CLOUD_REFUSED = "cloud_refused"
    PASSCODE_NEEDED = "passcode_needed"
    PASSCODE_REFUSED = "passcode_refused"
    NO_CREDENTIALS = "no_credentials"
    GATEWAY_OFFLINE = "gateway_offline"
    GATEWAY_NO_P2P = "gateway_no_p2p"
    GATEWAY_LOGIN = "gateway_login"
    GATEWAY_SILENT = "gateway_silent"
    CAMERA_NO_VIDEO = "camera_no_video"
    CAMERA_BAD_VIDEO = "camera_bad_video"
    CONNECTION_LOST = "connection_lost"
    OTHER = "other"


# The state of a camera whose last attempt worked.
OK = "ok"
STATES = [OK, *(reason.value for reason in Reason)]


class _Text(NamedTuple):
    problem: str
    advice: str


# What went wrong, and what to do about it. The log puts the state of the
# gateway and of the camera between the two.
_TEXT: dict[Reason, _Text] = {
    Reason.CLOUD_UNREACHABLE: _Text(
        "the Xiaomi cloud could not be reached",
        "Every connection needs credentials from the cloud. Check the internet "
        "connection and try again",
    ),
    Reason.CLOUD_LOGIN: _Text(
        "the Xiaomi cloud refused the account",
        "Sign in again if Home Assistant asks for it",
    ),
    Reason.CLOUD_REFUSED: _Text(
        "the Xiaomi cloud refused the request",
        "Check that the account owns the gateway and that the region is right",
    ),
    Reason.PASSCODE_NEEDED: _Text(
        "the Xiaomi cloud issued no credentials, most likely because the camera "
        "is protected in the Mi Home app",
        "Enter the passcode under Reconfigure on the integration entry, or turn "
        "off the passcode or fingerprint protection of the camera in Mi Home",
    ),
    Reason.PASSCODE_REFUSED: _Text(
        "the Xiaomi cloud issued no credentials although a passcode was sent",
        "Check the passcode under Reconfigure on the integration entry",
    ),
    Reason.NO_CREDENTIALS: _Text(
        "the Xiaomi cloud issued no credentials for the gateway",
        "Check that the camera works in the Mi Home app with the same account",
    ),
    Reason.GATEWAY_OFFLINE: _Text(
        "the gateway is not reachable",
        "Check that the gateway has power and Wi-Fi and that its address has not "
        "changed",
    ),
    Reason.GATEWAY_NO_P2P: _Text(
        "the gateway did not answer the video connection",
        "Unplug the gateway for a minute and try again",
    ),
    Reason.GATEWAY_LOGIN: _Text(
        "the gateway did not accept the login",
        "Try again; if it keeps happening, unplug the gateway for a minute",
    ),
    Reason.GATEWAY_SILENT: _Text(
        "the gateway accepted the connection and then stopped answering",
        "Unplug the gateway for a minute and try again",
    ),
    Reason.CAMERA_NO_VIDEO: _Text(
        "the gateway accepted the connection, but the camera sent no video",
        "The camera is most likely off, discharged or out of range of the gateway",
    ),
    Reason.CAMERA_BAD_VIDEO: _Text(
        "the camera sent data, but no usable picture",
        "Try again; the signal between the camera and the gateway may be weak",
    ),
    Reason.CONNECTION_LOST: _Text(
        "the video stopped while somebody was watching",
        "The gateway serves one viewer at a time, so Mi Home may have taken over; "
        "otherwise the camera went off or lost its signal",
    ),
    Reason.OTHER: _Text("the stream failed", "The error below is all that is known"),
}

_QUOTED = r'"(?:[^"\\]|\\.)*"'
_FAILED = re.compile(
    r"xiaomi: open failed did=(?P<did>\S*) mac=(?P<mac>\S*) stage=(?P<stage>\w+) "
    rf"after=(?P<after>[\d.]+)s wakeup=(?P<wakeup>{_QUOTED}) "
    rf"messages=(?P<messages>{_QUOTED}) steps=(?P<steps>{_QUOTED}) "
    rf"error=(?P<error>{_QUOTED})"
)
_OPENED = re.compile(
    r"xiaomi: opened did=(?P<did>\S*) mac=(?P<mac>\S*) after=(?P<after>[\d.]+)s "
    rf"wakeup=(?P<wakeup>{_QUOTED}) messages=(?P<messages>{_QUOTED}) "
    rf"steps=(?P<steps>{_QUOTED})"
)
# Written when the answer to the wake-up call comes, which can be after the
# camera is up.
_WAKEUP = re.compile(
    r"xiaomi: wakeup did=(?P<did>\S*) mac=(?P<mac>\S*) after=(?P<after>[\d.]+)s "
    rf"answer=(?P<answer>{_QUOTED})"
)
# After repeated failures go2rtc leaves the camera alone for a while.
_PAUSE = re.compile(
    r"xiaomi: pause did=(?P<did>\S*) mac=(?P<mac>\S*) for=(?P<seconds>\d+)s "
    r"failures=(?P<failures>\d+)"
)
# One viewing has reached its time limit; the stream is ended for everybody.
_LIMIT = re.compile(
    r"xiaomi: limit did=(?P<did>\S*) mac=(?P<mac>\S*) after=(?P<seconds>\d+)s"
)
# A viewer left open has asked for the camera again after the time limit. It stays
# off until nobody has asked for this long, or longer when players ask rarely.
_HOLD = re.compile(
    r"xiaomi: hold did=(?P<did>\S*) mac=(?P<mac>\S*) quiet=(?P<seconds>\d+)s"
)
# go2rtc's own line about a stream that was running. It quotes the error only
# when it has to.
_LOST = re.compile(
    rf"\berror=(?P<error>{_QUOTED}|\S+) "
    r"url=xiaomi://\S*?[?&]mac=(?P<mac>[0-9A-Fa-f]{12})"
)
_STOPPED = re.compile(
    r"\[streams\] stop producer url=xiaomi://\S*?[?&]mac=(?P<mac>[0-9A-Fa-f]{12})"
)
_NETWORK = re.compile(
    r"timeout|deadline exceeded|no such host|dial tcp|connection re(?:fused|set)"
    r"|unreachable|\bEOF\b|\btls\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StreamEvent:
    """One thing go2rtc said about one camera."""

    # "opened", "failed", "lost", "stopped", "wakeup", "pause", "limit" or "hold"
    kind: str
    mac: str
    reason: Reason | None = None
    error: str = ""
    after: float | None = None
    # The cloud's answer to the wake-up call, and what the gateway said on its
    # own. The answer says nothing about the camera: one that works gets "user
    # ack timeout" as well (#4). The gateway has not been seen to say anything.
    wakeup: str = ""
    messages: str = ""
    # How long each step of opening the camera took.
    steps: str = ""


def _unquote(text: str) -> str:
    """Undo Go's quoting, as far as error texts need it."""
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    return re.sub(
        r"\\(.)",
        lambda match: {"n": "; ", "t": " "}.get(match.group(1), match.group(1)),
        text[1:-1],
    )


def classify(stage: str, error: str) -> Reason:
    """Which party failed, from where go2rtc was and what it got."""
    if stage == "cloud":
        if "no P2P credentials" in error:
            if "passcode_sent=true" in error:
                return Reason.PASSCODE_REFUSED
            # Seen on a gateway whose camera was protected in Mi Home; it went
            # away as soon as the protection was turned off (#4).
            if "ret=-1" in error:
                return Reason.PASSCODE_NEEDED
            return Reason.NO_CREDENTIALS
        if "unauthorized" in error.lower():
            return Reason.CLOUD_LOGIN
        if _NETWORK.search(error):
            return Reason.CLOUD_UNREACHABLE
        return Reason.CLOUD_REFUSED

    for prefix, reason in (
        ("tutk: connect:", Reason.GATEWAY_NO_P2P),
        ("tutk: login:", Reason.GATEWAY_LOGIN),
        ("xiaomi: start media:", Reason.GATEWAY_SILENT),
        ("xiaomi: no media:", Reason.CAMERA_NO_VIDEO),
        ("xiaomi: no video in", Reason.CAMERA_BAD_VIDEO),
    ):
        if error.startswith(prefix):
            return reason
    return Reason.OTHER


def parse(line: str) -> StreamEvent | None:
    """The event in one line of go2rtc output, or None."""
    if match := _FAILED.search(line):
        error = _unquote(match["error"])
        return StreamEvent(
            kind="failed",
            mac=match["mac"].lower(),
            reason=classify(match["stage"], error),
            error=error,
            after=float(match["after"]),
            wakeup=_unquote(match["wakeup"]),
            messages=_unquote(match["messages"]),
            steps=_unquote(match["steps"]),
        )
    if match := _OPENED.search(line):
        return StreamEvent(
            kind="opened",
            mac=match["mac"].lower(),
            after=float(match["after"]),
            wakeup=_unquote(match["wakeup"]),
            messages=_unquote(match["messages"]),
            steps=_unquote(match["steps"]),
        )
    if match := _LIMIT.search(line):
        return StreamEvent(
            kind="limit", mac=match["mac"].lower(), after=float(match["seconds"])
        )
    if match := _HOLD.search(line):
        return StreamEvent(
            kind="hold", mac=match["mac"].lower(), after=float(match["seconds"])
        )
    if match := _WAKEUP.search(line):
        return StreamEvent(
            kind="wakeup",
            mac=match["mac"].lower(),
            after=float(match["after"]),
            wakeup=_unquote(match["answer"]),
        )
    if match := _PAUSE.search(line):
        return StreamEvent(
            kind="pause", mac=match["mac"].lower(), after=float(match["seconds"])
        )
    if match := _STOPPED.search(line):
        return StreamEvent(kind="stopped", mac=match["mac"].lower())
    if match := _LOST.search(line):
        return StreamEvent(
            kind="lost",
            mac=match["mac"].lower(),
            reason=Reason.CONNECTION_LOST,
            error=_unquote(match["error"]),
        )
    return None


def is_viewer_echo(line: str) -> bool:
    """True for a viewer's copy of a failure that has its own line already.

    RTSP, WebRTC and MSE each repeat the camera's error as `streams: ...`. The
    one thing only they know is that the video cannot be played by the viewer.
    """
    return 'error="streams: ' in line and "codecs not matched" not in line


@dataclass
class StreamHealth:
    """The record of one camera's streams since Home Assistant started."""

    state: str | None = None
    error: str = ""
    gateway: str = ""
    wakeup: str = ""
    messages: str = ""
    steps: str = ""
    opened_at: datetime | None = None
    stopped_at: datetime | None = None
    failed_at: datetime | None = None
    # Until when go2rtc leaves the camera alone.
    paused_until: datetime | None = None
    wake_seconds: float | None = None
    # Failures since the last success.
    failures: int = 0
    _warned: str | None = field(default=None, repr=False)
    _warned_at: datetime | None = field(default=None, repr=False)

    def opened(self, event: StreamEvent, now: datetime) -> int:
        """Note a success; returns how many failures came before it."""
        failures, self.failures = self.failures, 0
        self.state = OK
        self.error = self.gateway = ""
        self.woken(event)
        self.messages = event.messages
        self.steps = event.steps
        self.opened_at = now
        self.stopped_at = None
        self.paused_until = None
        self.wake_seconds = event.after
        self._warned = self._warned_at = None
        return failures

    def woken(self, event: StreamEvent) -> None:
        """Note the answer to the wake-up call, if the event has one."""
        if event.wakeup:
            self.wakeup = event.wakeup

    def stopped(self, now: datetime) -> float | None:
        """Note the end of a stream; returns how many seconds it ran."""
        if self.opened_at is None or self.stopped_at is not None:
            return None
        self.stopped_at = now
        return (now - self.opened_at).total_seconds()

    def failed(
        self, event: StreamEvent, reason: Reason, gateway: str, now: datetime
    ) -> bool:
        """Note a failure; returns whether it deserves a warning."""
        self.state = reason.value
        self.error = event.error
        self.gateway = gateway
        self.woken(event)
        self.messages = event.messages
        self.steps = event.steps
        self.failed_at = now
        self.failures += 1
        if (
            self._warned == self.state
            and self._warned_at is not None
            and now - self._warned_at < REPEAT_WARNING
        ):
            return False
        self._warned = self.state
        self._warned_at = now
        return True


def explain(state: str | None) -> tuple[str | None, str | None]:
    """(problem, advice) for a camera's state; nothing to say when it is fine."""
    if state is None or state == OK:
        return None, None
    return _TEXT[Reason(state)]


def refine(reason: Reason, gateway_answers: bool | None) -> Reason:
    """Tell a gateway that is gone from one that only refuses the video.

    `gateway_answers` is the result of asking it for a sign of life on the LAN,
    or None when it was not asked.
    """
    if reason is Reason.GATEWAY_NO_P2P and gateway_answers is False:
        return Reason.GATEWAY_OFFLINE
    return reason


def describe(
    camera_name: str, reason: Reason, event: StreamEvent, *, gateway: str, camera: str
) -> str:
    """One log message: what failed, the gateway, the camera, what to do."""
    problem, advice = _TEXT[reason]
    waited = f" after {event.after:.0f} s" if event.after is not None else ""
    details = [f"go2rtc{waited}: {event.error or 'no detail'}"]
    if event.steps:
        details.append(f"steps: {event.steps}")
    if event.messages:
        details.append(f"gateway messages: {event.messages}")
    return (
        f"{camera_name}: {problem}. Gateway: {gateway}. Camera: {camera}. "
        f"{advice}. ({'; '.join(details)})"
    )
