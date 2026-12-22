"""Constants for the IMILAB / Mijia EC2 integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "imilab_ec2"

# The gateway is the miot device; the cameras hang off it over the hidden
# `hodor-auth` WiFi. go2rtc needs this exact model string to pick the patched
# code path (it is a purely local switch -- it is never sent to the cloud).
GATEWAY_MODEL: Final = "chuangmi.gateway.ipc011"

# --- config entry keys -------------------------------------------------------

CONF_USER_ID: Final = "user_id"
CONF_PASS_TOKEN: Final = "pass_token"
# Stored so an expired token can be renewed without bothering anyone. Xiaomi
# rotates passTokens (an account migration will do it) and the only symptom is
# a silent 401 and cameras that stop -- not something a user should have to
# diagnose.
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_GATEWAY_HOST: Final = "gateway_host"
CONF_GATEWAY_TOKEN: Final = "gateway_token"
CONF_GATEWAY_DID: Final = "gateway_did"
CONF_CAMERAS: Final = "cameras"
# Where the account lives ("cn" = mainland China, the bare API host). Needed at
# runtime for calls the cloud relays to the gateway.
CONF_COUNTRY: Final = "country"

# --- options -----------------------------------------------------------------

CONF_RTSP_LISTEN: Final = "rtsp_listen"
CONF_API_LISTEN: Final = "api_listen"
CONF_WEBRTC_LISTEN: Final = "webrtc_listen"
CONF_WRITE_M3U: Final = "write_m3u"

# RTSP MUST stay reachable from the LAN: external players (Kodi via IPTV Simple)
# pull the streams straight off this port. Binding it to localhost silently
# breaks them, so ":8556" -- not "127.0.0.1:8556" -- is the default.
#
# The ports are deliberately NOT go2rtc's own 1984/8554/8555. Those are taken
# by the go2rtc add-on, Frigate and the WebRTC Camera integration, and a
# second go2rtc that cannot bind them serves nothing at all -- seen on a real
# setup running the go2rtc add-on next to this. Nor are they 11984/18554, which
# Home Assistant's own bundled go2rtc uses.
DEFAULT_RTSP_LISTEN: Final = ":8556"
DEFAULT_API_LISTEN: Final = ":1985"
DEFAULT_WEBRTC_LISTEN: Final = ":8557"

# --- polling -----------------------------------------------------------------

# Two cadences on purpose: motion is useless if it lags, battery does not move.
# Polling costs the camera nothing -- it answers from the mains-powered gateway.
FAST_INTERVAL: Final = 15
SLOW_INTERVAL: Final = 900
# When the gateway rejects its local token, the same state is read through the
# cloud instead -- politely, once a minute -- and the LAN is tried again only
# every half hour, since each failed attempt costs ~20 s of timeouts.
CLOUD_INTERVAL: Final = 60
LOCAL_RETRY_INTERVAL: Final = 1800
# When neither source answers, the last real reading is kept this long before
# the sensors go unavailable -- a Xiaomi login blip should not flap them.
STALE_GRACE: Final = 900
# How far back to look for the last motion event.
EVENT_LOOKBACK_DAYS: Final = 90

# How often to confirm the account token still works. Cheap, and it catches a
# rotation before anyone notices the cameras are dark.
TOKEN_CHECK_INTERVAL: Final = 21600  # 6 hours
# Never retry a failed renewal faster than this, so a genuinely wrong password
# cannot turn into a login loop against Xiaomi.
TOKEN_RETRY_COOLDOWN: Final = 600

# --- streams -----------------------------------------------------------------

# Quality names come from the official app, not from the subtype number, which
# is NOT monotonic: 0 = HD (1080p, the cap), 1 = Speed (720p), 2 = Fluent
# (1080p but measurably the worst). Measured against the app's own traffic.
STREAM_QUALITIES: Final = {
    "": 0,
    "_fluent": 2,
    "_low": 1,
}

QUALITY_LABELS: Final = {
    "": "HD 1080p",
    "_fluent": "Fluent 1080p",
    "_low": "Speed 720p",
}

# Waking a battery camera and negotiating P2P takes a while; this is normal and
# must not be mistaken for a failure.
COLD_START_SECONDS: Final = 20
