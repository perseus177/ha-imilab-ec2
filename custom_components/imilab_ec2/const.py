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
# The passcode that protects the camera in the Mi Home app, if there is one.
# The cloud issues no P2P credentials for a protected camera without it.
CONF_PASSCODE: Final = "passcode"
# Where the account lives ("cn" = mainland China, the bare API host). Needed at
# runtime for calls the cloud relays to the gateway.
CONF_COUNTRY: Final = "country"

# --- options -----------------------------------------------------------------

CONF_RTSP_LISTEN: Final = "rtsp_listen"
CONF_API_LISTEN: Final = "api_listen"
CONF_WEBRTC_LISTEN: Final = "webrtc_listen"
CONF_WRITE_M3U: Final = "write_m3u"
# How many minutes one stream may run; 0 is no limit. A viewer that never hung
# up kept a camera streaming for 74 minutes, and that is very likely what
# flattens these batteries.
CONF_MAX_VIEWING: Final = "max_viewing"
DEFAULT_MAX_VIEWING: Final = 5
# How many days to keep the clips the cameras record on motion; 0 is not to save
# them at all, which is the default because they take up space.
CONF_KEEP_CLIPS: Final = "keep_clips"
DEFAULT_KEEP_CLIPS: Final = 0
# Hours between two questions to a camera about its battery. 0 asks only a camera
# nothing has been heard from. A question wakes the camera for about two seconds,
# so once an hour is some 50 seconds a day, next to the half minute of every clip.
CONF_BATTERY_CHECK: Final = "battery_check"
DEFAULT_BATTERY_CHECK: Final = 1
# Seconds a camera keeps running after its last viewer. Kodi opens every stream
# twice in a row, and this lets the second one join the first.
LINGER_SECONDS: Final = 10
# Seconds between two requests to the cloud for the P2P credentials. It costs the
# camera nothing, neither it nor the gateway is asked.
RENEW_SECONDS: Final = 300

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
# The motion time is a record in the cloud; reading it reaches neither the
# gateway nor the camera.
EVENT_INTERVAL: Final = 60
# The battery and wifi state is asked of the gateway itself, on the LAN or
# through the cloud. The camera reports it on its own roughly every four hours,
# so asking more often shows nothing new. 0.7.12 asked every 15 s and a user
# then lost 50 % of battery in a day (#3). It is not established that the
# polling did it, but there is no reason to risk it.
STATE_INTERVAL: Final = 1800
# How soon to ask again when neither the LAN nor the cloud answered.
STATE_RETRY_INTERVAL: Final = 300
# When neither source answers, the last real reading is kept this long before
# the sensors go unavailable. Longer than STATE_INTERVAL, so that one failed
# read does not flap them.
STALE_GRACE: Final = 7200
# How often to ask the cloud for a low battery report.
LOW_BATTERY_INTERVAL: Final = 600
# A camera nobody has heard from for this many hours is worth a warning: its
# battery level stays at the last value however flat it is by now.
SILENT_HOURS: Final = 48
# How long a sign of life from the gateway stays valid. A viewer left open on a
# dead camera fails again every few seconds; the gateway is not asked each time.
PING_INTERVAL: Final = 60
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

# A camera that is awake answers in a tenth of a second, one that had to be woken
# takes more than a second.
AWAKE_ANSWER = 0.5
