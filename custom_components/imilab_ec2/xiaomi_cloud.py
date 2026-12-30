"""Xiaomi account client.

Ported rather than derived, because deriving it produced a string of subtle
differences that each broke sign-in in their own way.

The **login** follows go2rtc's `pkg/xiaomi/cloud.go`, which completes a
challenged sign-in entirely in-process:

    GET  /pass/serviceLogin?sid=xiaomiio&_json=true   -> _sign, sid, callback, qs
    POST /pass/serviceLoginAuth2  (form in the BODY)  -> ssecurity + passToken,
                                                        or a captcha, or a
                                                        verification demand
    GET  <location>                                   -> serviceToken cookie

A verification is started here, Xiaomi sends the code, and the code is
submitted here. Sending the user to Xiaomi's web page instead completes a
sign-in for the *browser* and leaves this client where it was, which loops
forever.

**Device discovery** follows the Xiaomi Cloud Map Extractor: RC4-encrypted
calls listing the account's homes (its own and the shared ones), then the
devices in each.

Responses carry a `&&&START&&&` guard that has to be stripped before parsing.

Why any of this is needed: these cameras cannot stream without the cloud, since
every connection fetches fresh P2P keys from it. Having to authenticate anyway,
we let the cloud tell us where the gateways are, what their device ids are and
what their local miio tokens are, instead of asking a human to type them in.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from yarl import URL

_LOGGER = logging.getLogger(__name__)

ACCOUNT_BASE = "https://account.xiaomi.com"
STS_CALLBACK = "https://sts.api.io.mi.com/sts"
JSON_GUARD = "&&&START&&&"
SID = "xiaomiio"
FORM_CT = "application/x-www-form-urlencoded"
TIMEOUT = 20
# A clip is about 3 MB, from a server in China that is slow at times.
FILE_TIMEOUT = 180
# One held-open long poll while waiting for the QR code to be scanned, and the
# pause before retrying one that failed outright.
QR_POLL_TIMEOUT = 60
QR_POLL_PAUSE = 2

# Servers to sweep when we do not know where the account lives. "cn" is the
# bare host; every other one is a subdomain. The sweep stops as soon as a
# gateway turns up.
COUNTRIES = ("cn", "de", "us", "ru", "sg", "i2", "tw", "in")

GATEWAY_MODELS = {"chuangmi.gateway.ipc011"}


class XiaomiCloudError(Exception):
    """Login or an API call failed."""


class XiaomiCloudUnreachable(XiaomiCloudError):
    """Xiaomi did not answer properly -- timeout, dropped connection, HTML page.

    Says nothing about the credentials. The token check must not treat it as an
    expired token, or a cloud hiccup turns into a re-authentication prompt.
    """


class CaptchaRequired(XiaomiCloudError):
    """Xiaomi wants a captcha solved before it will accept the password.

    Reported as code 87001. It typically appears after a few failed sign-in
    attempts from the same address, and the Cloud Map Extractor does not handle
    it at all -- there is no upstream implementation to copy here.

    The image can only be fetched with the session that will submit the answer,
    because Xiaomi ties it to an `ick` cookie, so it has to be shown to the user
    rather than linked.
    """

    def __init__(self, image_data_uri: str) -> None:
        super().__init__("captcha required")
        self.image_data_uri = image_data_uri


class CodeQuotaExhausted(XiaomiCloudError):
    """Xiaomi will not send any more verification codes for now (code 70022).

    Not a fault in the sign-in and not fixable in code. It appears to be a
    rolling window rather than a calendar day, so retrying keeps it alive --
    measured across two days of attempts. The passToken route needs no code and
    is unaffected.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class VerificationRequired(XiaomiCloudError):
    """Xiaomi has sent a code by email or SMS and is waiting for it.

    The code is already on its way by the time this is raised: unlike sending
    the user off to a web page, the verification is driven from here, so the
    only thing left is to type in what arrived.
    """

    def __init__(self, masked_phone: str, masked_email: str) -> None:
        super().__init__("verification code required")
        self.masked_phone = masked_phone
        self.masked_email = masked_email

    @property
    def destination(self) -> str:
        """Where the code went, as Xiaomi masks it."""
        return self.masked_email or self.masked_phone or "your registered contact"


class ClipGone(XiaomiCloudError):
    """The cloud no longer has this file."""


class QrExpired(XiaomiCloudError):
    """Nobody scanned the QR code before Xiaomi let it lapse (~5 minutes)."""


@dataclass(frozen=True)
class QrLogin:
    """A login QR code, and the same login as a link for a browser."""

    image_data_uri: str
    login_url: str


@dataclass(frozen=True)
class Clip:
    """What the cloud has of one motion: a video and a photo, both encrypted."""

    time: int
    video: str
    video_key: str
    photo: str
    photo_key: str

    @classmethod
    def from_event(cls, event: dict[str, Any]) -> Clip | None:
        """Read an event; its value is `[video, key, photo, key, "", "1"]`."""
        try:
            value = json.loads(event["value"])
            clip = cls(int(event["time"]), *value[:4])
        except (KeyError, TypeError, ValueError):
            return None
        names = (clip.video, clip.video_key, clip.photo, clip.photo_key)
        if not clip.video or not all(isinstance(name, str) for name in names):
            return None
        return clip


def decrypt_clip(key: str, data: bytes) -> bytes:
    """AES-256-CBC; the key is the MD5 of the event's key, written out in hex."""
    cipher = Cipher(
        algorithms.AES(hashlib.md5(key.encode()).hexdigest().encode()),
        modes.CBC(bytes(16)),
    )
    decryptor = cipher.decryptor()
    return decryptor.update(data) + decryptor.finalize()


@dataclass(frozen=True)
class CloudDevice:
    """One device as the account sees it."""

    did: str
    name: str
    model: str
    local_ip: str | None
    token: str | None
    country: str
    # As Mi Home reports it: 1 when a passcode protects the device.
    passcode_set: int | None = None

    @property
    def is_ec2_gateway(self) -> bool:
        return self.model in GATEWAY_MODELS


def api_host(country: str) -> str:
    """Base API URL for a country code."""
    prefix = "" if country == "cn" else f"{country}."
    return f"https://{prefix}api.io.mi.com/app"


def _to_json(text: str) -> Any:
    """Strip the guard and parse."""
    try:
        return json.loads(text.replace(JSON_GUARD, ""))
    except ValueError as err:
        raise XiaomiCloudError("unparseable response from Xiaomi") from err


def _rc4(key: bytes, payload: bytes) -> bytes:
    """RC4 with the first 1024 bytes of keystream discarded.

    Written out rather than pulling in pycryptodome, which Home Assistant does
    not guarantee is present. Matches `ARC4.new(key)` followed by encrypting
    1024 zero bytes before the real payload, which is what the original does.
    """
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]

    i = j = 0

    def stream(length: int) -> bytearray:
        nonlocal i, j
        out = bytearray(length)
        for n in range(length):
            i = (i + 1) & 0xFF
            j = (j + state[i]) & 0xFF
            state[i], state[j] = state[j], state[i]
            out[n] = state[(state[i] + state[j]) & 0xFF]
        return out

    stream(1024)  # drop, exactly as ARC4.encrypt(bytes(1024)) does
    keystream = stream(len(payload))
    return bytes(a ^ b for a, b in zip(payload, keystream, strict=True))


def _encrypt_rc4(password: str, payload: str) -> str:
    return base64.b64encode(_rc4(base64.b64decode(password), payload.encode())).decode()


def _decrypt_rc4(password: str, payload: str) -> bytes:
    return _rc4(base64.b64decode(password), base64.b64decode(payload))


def _reason(data: dict) -> str:
    """The most useful message Xiaomi gave us.

    Its `tips` field is a localised, human sentence -- "too many codes sent,
    try again tomorrow" -- while `desc` is often the same thing in Chinese.
    Discarding tips and showing a generic failure turns a clear answer into a
    mystery, which is exactly what happened with the daily code limit.
    """
    for key in ("tips", "desc", "description"):
        value = data.get(key)
        if value:
            return str(value)
    return "rejected"


def _image_mime(payload: bytes) -> str:
    """Sniff an image type; Xiaomi's own Content-Type is not usable."""
    if payload[:3] == bytes((0xFF, 0xD8, 0xFF)):
        return "image/jpeg"
    if payload[:4] == bytes((0x89, 0x50, 0x4E, 0x47)):
        return "image/png"
    if payload[:4] == b"GIF8":
        return "image/gif"
    return "image/jpeg"


def _generate_agent() -> str:
    suffix = "".join(chr(65 + b % 5) for b in os.urandom(13))
    prefix = "".join(chr(97 + b % 26) for b in os.urandom(18))
    return f"{prefix}-{suffix} APP/com.xiaomi.mihome APPV/10.5.201"


def _generate_nonce(millis: int) -> str:
    return base64.b64encode(
        os.urandom(8) + int(millis / 60000).to_bytes(4, byteorder="big")
    ).decode()


def _enc_signature(url: str, method: str, signed_nonce: str, params: dict) -> str:
    # The signed path drops a leading /app only. Splitting the URL on "com"
    # (as before) breaks on hosts and paths that contain it, such as
    # business.smartcamera.api.io.mi.com/common/app/get/eventlist.
    path = URL(url).path
    if path.startswith("/app/"):
        path = path[4:]
    parts = [method.upper(), path]
    parts.extend(f"{k}={v}" for k, v in params.items())
    parts.append(signed_nonce)
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


def _enc_params(
    url: str, method: str, signed_nonce: str, nonce: str, params: dict, ssecurity: str
) -> dict:
    params["rc4_hash__"] = _enc_signature(url, method, signed_nonce, params)
    for key, value in params.items():
        params[key] = _encrypt_rc4(signed_nonce, value)
    params.update(
        {
            "signature": _enc_signature(url, method, signed_nonce, params),
            "ssecurity": ssecurity,
            "_nonce": nonce,
        }
    )
    return params


class XiaomiCloud:
    """Minimal Xiaomi cloud client."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._agent = _generate_agent()
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        self._device_id = "".join(alphabet[b % len(alphabet)] for b in os.urandom(16))
        self.user_id: str | None = None
        self.c_user_id: str | None = None
        self.pass_token: str | None = None
        self.ssecurity: str | None = None
        self._service_token: str | None = None
        # Carries state across a challenged sign-in: credentials, the
        # captcha's ick cookie, and the verification flag and session. Mirrors
        # the auth map go2rtc keeps for exactly the same reason.
        self._auth: dict[str, str] = {}
        self._long_polling_url: str | None = None
        self._qr_deadline = 0.0

    # -- login ---------------------------------------------------------------
    #
    # Ported from go2rtc's pkg/xiaomi/cloud.go, which completes a challenged
    # sign-in entirely in-process: it starts the verification itself, has
    # Xiaomi send the code, and submits it. No browser is involved, which is
    # why the same account signs in there on the first attempt.

    async def async_login(self, username: str, password: str) -> None:
        """Sign in. Raises CaptchaRequired or VerificationRequired to continue."""
        self._auth["username"] = username
        self._auth["password"] = password
        await self._async_login_step()

    async def async_login_with_captcha(self, code: str) -> None:
        """Answer a captcha and carry on from wherever it interrupted."""
        self._auth["captcha_code"] = code
        if self._auth.get("flag"):
            # The captcha interrupted the verification, not the password.
            await self._async_send_ticket()
            return
        await self._async_login_step()

    async def async_login_with_verify(self, ticket: str) -> None:
        """Submit the code Xiaomi sent by email or SMS."""
        flag = self._auth.get("flag")
        if not flag:
            raise XiaomiCloudError("no verification in progress")
        name = self._verify_name()
        # go2rtc builds this parameter without an "=" and Xiaomi accepts it.
        # Kept identical rather than tidied: this is the form known to work.
        params = f"_flag{flag}&ticket={ticket}&trust=false&_json=true"
        data = await self._async_raw(
            "POST",
            f"{ACCOUNT_BASE}/identity/auth/verify{name}?{params}",
            cookies=f"identity_session={self._auth.get('identity_session', '')}",
        )
        location = data.get("location")
        if not location:
            raise XiaomiCloudError(_reason(data))
        await self._async_finish(location)

    async def _async_login_step(self) -> None:
        first = await self._async_raw(
            "GET", f"{ACCOUNT_BASE}/pass/serviceLogin?_json=true&sid={SID}"
        )
        # sid, callback and qs are taken from this response. Hardcoding them is
        # one of the ways a hand-rolled client drifts from the real one.
        digest = hashlib.md5(self._auth["password"].encode()).hexdigest()
        form = {
            "_json": "true",
            "hash": digest.upper(),
            "sid": first.get("sid", SID),
            "callback": first.get("callback", STS_CALLBACK),
            "_sign": first.get("_sign", ""),
            "qs": first.get("qs", ""),
            "user": self._auth["username"],
        }
        cookies = f"deviceId={self._device_id}"
        if self._auth.get("captcha_code"):
            form["captCode"] = self._auth["captcha_code"]
            cookies += f"; ick={self._auth.get('ick', '')}"

        data = await self._async_raw(
            "POST",
            f"{ACCOUNT_BASE}/pass/serviceLoginAuth2",
            form=form,
            cookies=cookies,
        )

        # Reset the state bag to just the credentials before handling whatever
        # comes next, exactly as go2rtc does. A captcha code is single use, and
        # carrying a spent one forward taints the next step.
        self._auth = {
            "username": self._auth.get("username", ""),
            "password": self._auth.get("password", ""),
        }

        captcha = data.get("captchaUrl") or data.get("captchaURL")
        if captcha:
            await self._async_get_captcha(captcha)
        notification = data.get("notificationUrl")
        if notification:
            await self._async_auth_start(notification)

        location = data.get("location")
        if not location:
            _LOGGER.debug(
                "serviceLogin refused us: %s",
                {k: v for k, v in data.items() if k not in ("passToken", "ssecurity")},
            )
            raise XiaomiCloudError(f"{_reason(data)} (code {data.get('code')})")

        self._auth.clear()
        self.ssecurity = data.get("ssecurity")
        self.pass_token = data.get("passToken")
        await self._async_finish(location)

    async def _async_get_captcha(self, captcha_url: str) -> None:
        """Fetch the captcha image and hand it up; the ick cookie is kept."""
        url = captcha_url
        if url.startswith("/"):
            url = ACCOUNT_BASE + url
        try:
            async with self._session.get(
                url,
                headers={
                    "User-Agent": self._agent,
                    "Cookie": f"deviceId={self._device_id}",
                },
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                payload = await response.read()
                ick = response.cookies.get("ick")
                if ick:
                    self._auth["ick"] = ick.value
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"captcha image: {err}") from err

        # Xiaomi serves this as application/octet-stream, so the type comes
        # from the magic bytes rather than the header.
        encoded = base64.b64encode(payload).decode()
        raise CaptchaRequired(f"data:{_image_mime(payload)};base64,{encoded}")

    async def _async_auth_start(self, notification_url: str) -> None:
        """Begin verification and have Xiaomi send the code."""
        url = notification_url.replace(
            "/fe/service/identity/authStart", "/identity/list", 1
        )
        data, jar = await self._async_raw_with_cookies("GET", url)
        self._auth["flag"] = str(data.get("flag", ""))
        session = jar.get("identity_session")
        if session:
            self._auth["identity_session"] = session.value
        await self._async_send_ticket()

    def _verify_name(self) -> str:
        return {"4": "Phone", "8": "Email"}.get(self._auth.get("flag", ""), "")

    async def _async_send_ticket(self) -> None:
        """Ask Xiaomi to send the code, then report where it went."""
        name = self._verify_name()
        flag = self._auth.get("flag", "")
        cookies = f"identity_session={self._auth.get('identity_session', '')}"

        info = await self._async_raw(
            "GET",
            f"{ACCOUNT_BASE}/identity/auth/verify{name}?_flag={flag}&_json=true",
            cookies=cookies,
        )

        send_cookies = cookies
        captcha_code = self._auth.get("captcha_code", "")
        if captcha_code:
            send_cookies += f"; ick={self._auth.get('ick', '')}"

        sent = await self._async_raw(
            "POST",
            f"{ACCOUNT_BASE}/identity/auth/send{name}Ticket",
            form={"_json": "true", "icode": captcha_code, "retry": "0"},
            cookies=send_cookies,
        )

        captcha = sent.get("captchaUrl") or sent.get("captchaURL")
        if captcha:
            await self._async_get_captcha(captcha)
        if sent.get("code") not in (0, None):
            if sent.get("code") == 70022:
                raise CodeQuotaExhausted(_reason(sent))
            raise XiaomiCloudError(_reason(sent))

        raise VerificationRequired(
            info.get("maskedPhone") or "", info.get("maskedEmail") or ""
        )

    # -- QR login --------------------------------------------------------------
    #
    # Ported from the Xiaomi Cloud Map Extractor (v3), which offers this next to
    # the password sign-in. The owner scans a code in the Mi Home app -- or
    # opens the link and signs in on Xiaomi's own page -- and Xiaomi completes
    # the login for THIS client by answering a long poll. No password, captcha
    # or verification code ever passes through here, so the daily code quota
    # (70022) cannot get in the way, and the answer carries a passToken, which
    # is exactly what go2rtc needs.

    async def async_qr_start(self) -> QrLogin:
        """Ask Xiaomi for a login QR code and remember where to wait for it."""
        first = await self._async_raw(
            "GET", f"{ACCOUNT_BASE}/pass/serviceLogin?_json=true&sid={SID}"
        )
        location = URL(first.get("location") or "")
        params = {
            "_qrsize": "480",
            "qs": first.get("qs", ""),
            "bizDeviceType": "",
            "callback": first.get("callback", STS_CALLBACK),
            "_json": "true",
            "theme": "",
            "sid": SID,
            "needTheme": "false",
            "showActiveX": "false",
            "serviceParam": location.query.get("serviceParam", ""),
            "_local": "en_GB",
            "_sign": first.get("_sign", ""),
            "_dc": str(int(time.time() * 1000)),
        }
        data = await self._async_raw(
            "GET", str(URL(f"{ACCOUNT_BASE}/longPolling/loginUrl").with_query(params))
        )
        if data.get("code") != 0 or not data.get("qr") or not data.get("lp"):
            raise XiaomiCloudError(f"no QR code: {_reason(data)}")

        try:
            async with self._session.get(
                data["qr"],
                headers={"User-Agent": self._agent},
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                payload = await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"QR image: {err}") from err

        self._long_polling_url = data["lp"]
        self._qr_deadline = time.monotonic() + int(data.get("timeout") or 300)
        encoded = base64.b64encode(payload).decode()
        return QrLogin(
            image_data_uri=f"data:{_image_mime(payload)};base64,{encoded}",
            login_url=data.get("loginUrl", ""),
        )

    async def async_qr_wait(self) -> None:
        """Wait until the code is scanned, then finish the sign-in.

        The poll is held open by Xiaomi and answered the moment the owner
        confirms in the app. A single request may time out before that, so it
        is repeated until the code itself expires.
        """
        if not self._long_polling_url:
            raise XiaomiCloudError("no QR login in progress")
        data: dict[str, Any] | None = None
        while data is None:
            if time.monotonic() > self._qr_deadline:
                raise QrExpired("the QR code expired before it was scanned")
            try:
                async with self._session.get(
                    self._long_polling_url,
                    headers={"User-Agent": self._agent, "Connection": "keep-alive"},
                    timeout=aiohttp.ClientTimeout(total=QR_POLL_TIMEOUT),
                ) as response:
                    text = await response.text()
                    status = response.status
            except TimeoutError:
                continue
            except aiohttp.ClientError as err:
                _LOGGER.debug("QR long poll failed, retrying: %s", err)
                await asyncio.sleep(QR_POLL_PAUSE)
                continue
            if status != 200:
                _LOGGER.debug("QR long poll answered HTTP %s, retrying", status)
                await asyncio.sleep(QR_POLL_PAUSE)
                continue
            data = _to_json(text)

        self._long_polling_url = None
        if data.get("code") != 0 or not data.get("location"):
            raise XiaomiCloudError(f"QR sign-in refused: {_reason(data)}")
        self.user_id = str(data.get("userId") or "") or None
        self.c_user_id = data.get("cUserId")
        self.ssecurity = data.get("ssecurity")
        self.pass_token = data.get("passToken")
        await self._async_finish(data["location"])
        if not self.pass_token:
            raise XiaomiCloudError("QR sign-in returned no passToken")

    async def async_login_with_token(self, user_id: str, pass_token: str) -> None:
        """Sign in using a passToken -- no password, no challenge."""
        data = await self._async_raw(
            "GET",
            f"{ACCOUNT_BASE}/pass/serviceLogin?_json=true&sid={SID}",
            cookies=f"userId={user_id}; passToken={pass_token}",
        )
        location = data.get("location")
        if not location:
            raise XiaomiCloudError("passToken rejected")
        self.ssecurity = data.get("ssecurity")
        self.pass_token = data.get("passToken") or pass_token
        self.user_id = user_id
        await self._async_finish(location)

    async def _async_finish(self, location: str) -> None:
        """Follow the callback; this is what mints userId and serviceToken."""
        try:
            async with self._session.get(
                location,
                headers={"User-Agent": self._agent},
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                for name, cookie in response.cookies.items():
                    if name == "userId":
                        self.user_id = cookie.value
                    elif name == "cUserId":
                        self.c_user_id = cookie.value
                    elif name == "serviceToken":
                        self._service_token = cookie.value
                    elif name == "passToken":
                        self.pass_token = cookie.value
                pragma = response.headers.get("Extension-Pragma")
                if pragma:
                    try:
                        self.ssecurity = json.loads(pragma).get(
                            "ssecurity", self.ssecurity
                        )
                    except ValueError:
                        pass
        except (aiohttp.ClientError, TimeoutError) as err:
            # Some aiohttp errors stringify to nothing; name the class then.
            raise XiaomiCloudUnreachable(
                f"could not complete sign-in: {str(err) or type(err).__name__}"
            ) from err

        if not self._service_token:
            raise XiaomiCloudError("sign-in did not yield a serviceToken")

    async def _async_raw(
        self,
        method: str,
        url: str,
        form: dict[str, str] | None = None,
        cookies: str | None = None,
    ) -> dict[str, Any]:
        data, _ = await self._async_raw_with_cookies(method, url, form, cookies)
        return data

    async def _async_raw_with_cookies(
        self,
        method: str,
        url: str,
        form: dict[str, str] | None = None,
        cookies: str | None = None,
    ) -> tuple[dict[str, Any], Any]:
        """One account call. The form goes in the BODY, as go2rtc sends it."""
        headers = {"User-Agent": self._agent}
        if cookies:
            headers["Cookie"] = cookies
        try:
            async with self._session.request(
                method,
                url,
                data=form,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                text = await response.text()
                jar = response.cookies
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudUnreachable(
                f"{url}: {str(err) or type(err).__name__}"
            ) from err

        if not text.startswith(JSON_GUARD):
            raise XiaomiCloudUnreachable(f"unexpected response: {text[:200]}")
        try:
            parsed = json.loads(text[len(JSON_GUARD) :])
        except ValueError as err:
            raise XiaomiCloudError("unparseable response from Xiaomi") from err
        if not isinstance(parsed, dict):
            raise XiaomiCloudError("unexpected response shape")
        return parsed, jar

    # -- encrypted API -------------------------------------------------------

    def _signed_nonce(self, nonce: str) -> str:
        digest = hashlib.sha256(
            base64.b64decode(self.ssecurity or "") + base64.b64decode(nonce)
        )
        return base64.b64encode(digest.digest()).decode()

    async def _async_api(
        self, url: str, params: dict[str, str], method: str = "POST"
    ) -> Any:
        """RC4-encrypted API call, the way the Mi Home app makes them."""
        if not (self.ssecurity and self.user_id and self._service_token):
            raise XiaomiCloudError("not logged in")

        nonce = _generate_nonce(round(time.time() * 1000))
        signed = self._signed_nonce(nonce)
        fields = _enc_params(url, method, signed, nonce, dict(params), self.ssecurity)

        headers = {
            "Accept-Encoding": "identity",
            "User-Agent": self._agent,
            "Content-Type": FORM_CT,
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        cookies = {
            "userId": str(self.user_id),
            "yetAnotherServiceToken": str(self._service_token),
            "serviceToken": str(self._service_token),
            "locale": "en_GB",
            "timezone": "GMT+02:00",
            "is_daylight": "1",
            "dst_offset": "3600000",
            "channel": "MI_APP_STORE",
        }

        try:
            async with self._session.request(
                method,
                url,
                params=fields,
                headers=headers,
                cookies=cookies,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                if response.status != 200:
                    raise XiaomiCloudError(f"{url}: HTTP {response.status}")
                text = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"{url}: {err}") from err

        return self._read(url, text, fields["_nonce"])

    def _read(self, url: str, text: str, nonce: str) -> Any:
        """Decode a reply.

        What is not from the cloud at all -- the page of a hotspot or of a proxy
        that answers in its place -- is a failure of the cloud like any other. As
        a ValueError it used to end the whole update, and with it the sensors that
        do not need the cloud.
        """
        try:
            if text.lstrip().startswith("{"):
                # Errors come back as plain JSON rather than encrypted.
                return json.loads(text)
            return json.loads(_decrypt_rc4(self._signed_nonce(nonce), text))
        except ValueError as err:
            raise XiaomiCloudError(f"{url}: unreadable reply ({err})") from err

    async def async_last_event(
        self, country: str, did: str, since: int, key: str = "motion"
    ) -> tuple[dict[str, Any] | None, Any]:
        """The newest event of one kind the gateway reported to the cloud.

        The gateway files each one in its device data under type `event`, key
        `motion` or `low_battery`, with `time` in seconds. The camera event list that newer
        Xiaomi cameras use (`common/app/get/eventlist`) stays empty for this
        gateway. Returns (event or None, raw reply for the diagnostics).
        """
        payload = {
            "did": did,
            "type": "event",
            "key": key,
            "time_start": since,
            "time_end": int(time.time()) + 60,
            "limit": 1,
        }
        reply = await self._async_api(
            api_host(country) + "/user/get_user_device_data",
            {"data": json.dumps(payload)},
        )
        if not isinstance(reply, dict) or reply.get("code") not in (0, None):
            raise XiaomiCloudError(f"{key} events: {str(reply)[:200]}")
        events = [item for item in reply.get("result") or [] if isinstance(item, dict)]
        return (events[0] if events else None), reply

    async def async_event_times(
        self, country: str, did: str, since: int, key: str
    ) -> list[int]:
        """When the gateway reported this event, newest first, in epoch seconds."""
        events = await self.async_events(country, did, since, key)
        return sorted({int(event["time"]) for event in events}, reverse=True)

    async def async_clips(self, country: str, did: str, since: int) -> list[Clip]:
        """The recorded motions since then, whether their files still exist or not."""
        events = await self.async_events(country, did, since, "motion")
        return [clip for event in events if (clip := Clip.from_event(event))]

    async def async_people(self, country: str, did: str, names: list[str]) -> set[str]:
        """Those of the clips that show a person, as the cloud has tagged them.

        A clip that is not among them has nobody in it, or was not looked at yet.
        """
        payload = {
            "did": did,
            "region": country.upper(),
            "fileIds": json.dumps({"fileIds": names}),
        }
        prefix = "" if country == "cn" else f"{country}."
        reply = await self._async_api(
            f"https://{prefix}business.smartcamera.api.io.mi.com"
            "/miot/camera/app/v1/tags",
            {"data": json.dumps(payload)},
        )
        data = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(data, dict) or reply.get("code") not in (0, None):
            raise XiaomiCloudError(f"people: {str(reply)[:200]}")
        return {
            item.get("fileId")
            for item in data.get("detectionTags") or []
            if isinstance(item, dict) and "people" in (item.get("tags") or [])
        }

    async def async_file(self, country: str, did: str, name: str) -> bytes:
        """Download a file the gateway has uploaded; it is still encrypted."""
        reply = await self._async_api(
            api_host(country) + "/home/getfileurl",
            {"data": json.dumps({"did": did, "obj_name": name})},
        )
        result = reply.get("result") if isinstance(reply, dict) else None
        url = result.get("url") if isinstance(result, dict) else None
        if not url:
            raise XiaomiCloudError(f"no address for a clip: {str(reply)[:200]}")
        # The address is signed, so keep it out of the error messages.
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=FILE_TIMEOUT)
            ) as response:
                if response.status == 404:
                    raise ClipGone("no longer in the cloud")
                if response.status != 200:
                    raise XiaomiCloudError(f"clip download: HTTP {response.status}")
                return await response.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise XiaomiCloudError(f"clip download: {type(err).__name__}") from err

    async def async_events(
        self, country: str, did: str, since: int, key: str, pages: int = 40
    ) -> list[dict[str, Any]]:
        """Every event of one kind since then, newest first.

        The cloud decides how many it returns at a time, so go on from the
        oldest one until there are no more, or `pages` replies have been read.
        """
        events: list[dict[str, Any]] = []
        until = int(time.time()) + 60
        for _ in range(pages):
            payload = {
                "did": did,
                "type": "event",
                "key": key,
                "time_start": since,
                "time_end": until,
                "limit": 100,
            }
            reply = await self._async_api(
                api_host(country) + "/user/get_user_device_data",
                {"data": json.dumps(payload)},
            )
            if not isinstance(reply, dict) or reply.get("code") not in (0, None):
                raise XiaomiCloudError(f"{key} history: {str(reply)[:200]}")
            page = [
                item
                for item in reply.get("result") or []
                if isinstance(item, dict) and str(item.get("time", "")).isdigit()
            ]
            if not page:
                break
            events += page
            until = min(int(item["time"]) for item in page) - 1
        return events

    async def async_p2p_probe(
        self, country: str, did: str, passcode: str | None = None
    ) -> dict[str, Any]:
        """What the cloud answers when asked for P2P credentials, without them.

        go2rtc makes the first of these calls before every connection. For some
        owners it succeeds and issues nothing (#4). So this asks the way go2rtc
        does, asks the endpoint newer cameras use, and, if the account's own
        server issued nothing, asks the other servers too. Only status fields
        and the names of the filled fields are kept, never a value. Nothing
        here connects to the camera or opens a stream.
        """
        # Any 32 bytes are a valid public key, and nobody will use this one.
        key = os.urandom(32).hex()
        legacy = {"did": did, "toSignAppData": key}
        if passcode:
            legacy["pincode"] = passcode
        probe: dict[str, Any] = {
            "passcode_sent": bool(passcode),
            "passcode_set_in_mi_home": await self._async_passcode_set(country, did),
            "devicepass": await self._async_probe(
                country, "/device/devicepass", legacy
            ),
            "miss_get_vendor": await self._async_probe(
                country,
                "/v2/device/miss_get_vendor",
                {"app_pubkey": key, "did": did, "support_vendors": "TUTK_CS2_MTP"},
            ),
        }
        if "p2p_id" not in probe["devicepass"].get("filled", ()):
            others = [server for server in COUNTRIES if server != country]
            replies = await asyncio.gather(
                *(
                    self._async_probe(server, "/device/devicepass", legacy)
                    for server in others
                )
            )
            probe["devicepass_other_servers"] = dict(zip(others, replies, strict=True))
        return probe

    async def _async_passcode_set(self, country: str, did: str) -> Any:
        """Whether Mi Home protects the device, as far as the device list says."""
        try:
            gateways = await self.async_find_gateways(country)
        except (XiaomiCloudError, ValueError) as err:
            return f"unknown: {err}"
        for gateway in gateways:
            if gateway.did == did:
                return gateway.passcode_set
        return "unknown: not in the device list"

    async def _async_probe(
        self, country: str, path: str, payload: dict[str, str]
    ) -> dict[str, Any]:
        """One probe call, reduced to what is safe to paste into a bug report."""
        try:
            reply = await self._async_api(
                api_host(country) + path, {"data": json.dumps(payload)}
            )
        except (XiaomiCloudError, ValueError) as err:
            return {"error": str(err)}
        if not isinstance(reply, dict):
            return {"error": f"unexpected reply of type {type(reply).__name__}"}
        summary = {key: reply.get(key) for key in ("code", "message")}
        result = reply.get("result")
        if isinstance(result, dict):
            summary |= {key: result.get(key) for key in ("ret", "region")}
            summary["filled"] = sorted(key for key, value in result.items() if value)
            summary["empty"] = sorted(key for key, value in result.items() if not value)
        return summary

    async def async_device_rpc(
        self, country: str, did: str, method: str, params: list[Any] | None = None
    ) -> Any:
        """Run a miio method on a device, relayed by the cloud.

        The gateway keeps its own connection to Xiaomi, and the cloud passes
        the call down it -- the same path the Mi Home app uses away from home.
        So this needs the account, not the device's local miio token, which is
        exactly what helps when the gateway rejects that token on the LAN.
        Nothing reaches the camera: the gateway answers from its own state.
        """
        url = api_host(country) + f"/home/rpc/{did}"
        payload = {
            "id": int(time.time()) % 100000,
            "method": method,
            "params": params or [],
        }
        reply = await self._async_api(url, {"data": json.dumps(payload)})
        if not isinstance(reply, dict):
            raise XiaomiCloudError(f"{method} via cloud: unexpected reply")
        code = reply.get("code")
        if code not in (0, None):
            raise XiaomiCloudError(
                f"{method} via cloud: code {code}: {reply.get('message', '')}"
            )
        return reply.get("result")

    # -- discovery -----------------------------------------------------------

    async def _async_homes(self, country: str) -> list[tuple[int, str]]:
        """(home_id, owner_id) for the account's own and shared homes."""
        url = api_host(country) + "/v2/homeroom/gethome"
        params = {
            "data": json.dumps(
                {
                    "fg": True,
                    "fetch_share": True,
                    "fetch_share_dev": True,
                    "limit": 300,
                    "app_ver": 7,
                }
            )
        }
        result = (await self._async_api(url, params) or {}).get("result") or {}
        homes: list[tuple[int, str]] = []
        for key in ("homelist", "share_home_list"):
            for home in result.get(key) or []:
                homes.append((int(home["id"]), home["uid"]))
        return homes

    async def _async_devices_in_home(
        self, country: str, home_id: int, owner_id: str
    ) -> list[CloudDevice]:
        url = api_host(country) + "/v2/home/home_device_list"
        params = {
            "data": json.dumps(
                {
                    "home_id": home_id,
                    "home_owner": owner_id,
                    "limit": 200,
                    "get_split_device": True,
                    "support_smart_home": True,
                }
            )
        }
        result = (await self._async_api(url, params) or {}).get("result") or {}
        return [
            CloudDevice(
                did=str(device.get("did", "")),
                name=str(device.get("name", "")),
                model=str(device.get("model", "")),
                local_ip=device.get("localip") or None,
                token=device.get("token") or None,
                country=country,
                passcode_set=(
                    extra.get("isSetPincode")
                    if isinstance(extra := device.get("extra"), dict)
                    else None
                ),
            )
            for device in result.get("device_info") or []
            if isinstance(device, dict)
        ]

    async def async_find_gateways(
        self, country: str | None = None
    ) -> list[CloudDevice]:
        """EC2 gateways on the account, sweeping servers until some turn up.

        Which server an account lives on is not knowable in advance -- asking
        the wrong one answers with an empty list rather than an error -- so each
        is tried in turn and the sweep stops at the first that yields a gateway.
        """
        found: dict[str, CloudDevice] = {}
        # An explicit choice is honoured; otherwise sweep every server.
        candidates = (country,) if country else COUNTRIES
        for server in candidates:
            try:
                homes = await self._async_homes(server)
            except (XiaomiCloudError, ValueError, KeyError, TypeError) as err:
                _LOGGER.debug("gethome failed for %r: %s", server, err)
                continue
            for home_id, owner_id in homes:
                try:
                    devices = await self._async_devices_in_home(
                        server, home_id, owner_id
                    )
                except (XiaomiCloudError, ValueError, KeyError, TypeError) as err:
                    _LOGGER.debug("home_device_list failed for %r: %s", server, err)
                    continue
                for device in devices:
                    if device.is_ec2_gateway:
                        found.setdefault(device.did, device)
            if found:
                break
        return list(found.values())


__all__ = [
    "CloudDevice",
    "CodeQuotaExhausted",
    "VerificationRequired",
    "XiaomiCloud",
    "XiaomiCloudError",
    "api_host",
]
