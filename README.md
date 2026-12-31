# IMILAB / Mijia EC2 cameras for Home Assistant

Home Assistant integration for **IMILAB / Mijia EC2** battery cameras
(`CMSXJ11A`) and their gateway (`chuangmi.gateway.ipc011`).

These cameras have **no RTSP and no ONVIF**. Video only ever leaves them over a
proprietary P2P protocol (TUTK) to their own gateway. This integration brings
them into Home Assistant as ordinary camera entities, and keeps the
[clips they record on motion](#motion-clips) if you like.

## How it works

Upstream [go2rtc](https://github.com/AlexxIT/go2rtc) cannot talk to this
hardware. The three things it was missing — the per-camera `mac` parameter, the
EC2 quality mapping and the `DecodeVideo` path — are in
[PR #2446](https://github.com/AlexxIT/go2rtc/pull/2446), which is not merged.

Rather than wait for that, this integration **ships its own pinned go2rtc build**
and runs it as a subprocess, the same way AlexxIT's *WebRTC Camera* integration
runs stock go2rtc. Consequences, all deliberate:

* upstream releases can never break you — the binary is pinned;
* nothing has to be merged for this to work;
* no hand-built binary in `/addons` that nobody can reproduce;
* works on Container and Core installs, not only on HAOS where add-ons exist.

The camera entity itself implements no video at all. Exactly like the Reolink
integration, it hands Home Assistant an RTSP URL and the `stream` component does
the rest.

## Installation

1. HACS → ⋮ → **Custom repositories** → add this repository, category
   **Integration**.
2. Install **IMILAB / Mijia EC2 cameras**, then restart Home Assistant.
3. **Settings → Devices & Services → Add Integration → IMILAB / Mijia EC2**.

## Signing in

Three ways in, offered in this order:

1. **QR code (recommended).** The same login the Xiaomi Cloud Map Extractor
   offers. Scan the code in the Mi Home app signed in to the account that
   **owns** the cameras, or open the link and sign in on Xiaomi's own page.
   Xiaomi then completes the sign-in for Home Assistant. No password, captcha
   or verification code goes through the integration, so Xiaomi's daily limit
   on verification codes cannot block it. The code is valid for about five
   minutes.
2. **Username and password.** Captchas and email/SMS codes are handled in the
   dialog. Repeated attempts can run into Xiaomi's code limit (error 70022),
   which lasts at least a day; use the QR code instead.
3. **User ID and passToken.** For an existing setup that already has one.

The same three are offered when Xiaomi stops accepting the stored token.

## Configuration

| Field | Required | What it is |
|---|---|---|
| Gateway IP address | yes | The gateway on your LAN, e.g. `192.168.1.183` |
| Xiaomi user ID | yes | The numeric ID of the account that **owns** the cameras |
| Xiaomi passToken | yes | Cloud credential (`V1:…`) |
| Gateway miio token | no | 32 hex characters; unlocks discovery and sensors |

The gateway's device id is read during an unencrypted handshake, so you never
have to look up a `did`.

**The account must own the cameras.** An account they are merely *shared* with
gets `permit deny` from the cloud, because it is never issued P2P keys.

### Why the miio token is optional

Streaming needs only the account, the gateway address and each camera's MAC.
The miio token buys you camera auto-discovery and the battery/motion sensors.

Xiaomi rotates device tokens — an account migration will do it — and a stale
token must not stand between you and your video. So if the token is missing or
rejected, setup falls back to entering camera MACs by hand and streaming works
normally; only the sensors are unavailable.

Enter MACs as `B8DE5E4D1C25` or `B8DE5E4D1C25=Balcony`, comma or newline
separated.

## Streams and external players

Each camera gets three go2rtc streams. Quality names follow the **official app**,
not the `subtype` number, which is not monotonic:

| Stream | `subtype` | Resolution |
|---|---|---|
| `<mac>` | 0 | HD 1080p — the cap of this hardware |
| `<mac>_fluent` | 2 | 1080p, measurably the worst |
| `<mac>_low` | 1 | Speed 720p |

RTSP defaults to `:8556` **on every interface, on purpose**. External players —
Kodi via IPTV Simple, for example — pull these streams directly. Binding RTSP to
`127.0.0.1` silently breaks them.

Stream names are a contract. Renaming one breaks any playlist pointing at it.

The bundled go2rtc deliberately avoids go2rtc's usual ports: API `:1985`,
RTSP `:8556`, WebRTC `:8557`. The usual 1984/8554/8555 are typically held by
the go2rtc add-on, Frigate or WebRTC Camera, and a go2rtc that cannot bind its
ports serves nothing. Home Assistant's own bundled go2rtc (`127.0.0.1:11984`,
`:18554`) does not collide either. All three ports can be changed under
**Configure** on the integration entry.

An address in front of the port limits who can connect: `127.0.0.1:1985` keeps
the go2rtc API and web UI off your network, and `127.0.0.1:8556` does the same
for RTSP, which then no longer reaches external players. Use `127.0.0.1` or no
address at all; the integration itself connects through `127.0.0.1`.

### Several viewers at once

Any number of people can watch the same camera, in Home Assistant and in external
players. They share one connection to the gateway, so a second viewer costs the
camera nothing. Two things to know:

* **Use the same quality everywhere.** Another quality is another connection, and
  the gateway serves only one. HD is the one Home Assistant uses.
* **Give everybody their own switch** if a switch shows your camera card. With a
  shared one, whoever turns it off ends the picture for the others as well. End
  the stream when the last switch is off:

  ```yaml
  triggers:
    - trigger: state
      entity_id:
        - input_boolean.balcony_camera_alice
        - input_boolean.balcony_camera_bob
      to: "on"
      id: start
    - trigger: state
      entity_id:
        - input_boolean.balcony_camera_alice
        - input_boolean.balcony_camera_bob
      to: "off"
      id: stop
  actions:
    - choose:
        - conditions:
            - condition: trigger
              id: start
          sequence:
            - action: button.press
              target:
                entity_id: button.balcony_camera_allow_viewing
        - conditions:
            - condition: trigger
              id: stop
            - condition: state
              entity_id:
                - input_boolean.balcony_camera_alice
                - input_boolean.balcony_camera_bob
              state: "off"
          sequence:
            - action: imilab_ec2.stop_stream
              target:
                entity_id: camera.balcony_camera
              data:
                keep_players: true
  mode: queued
  ```

If you use the WebRTC Camera card, note that since its v3.7.0 only administrators
may use the `server:` option by default. For everybody else set `entity:` to the
camera instead, or allow custom servers in the options of WebRTC Camera (v3.7.1 or
newer).

## Motion clips

On every motion the gateway uploads a 30 second video (1080p, with sound) and a
photo to the Xiaomi cloud, which drops them again after a while. The integration
can keep them: set *Days to keep motion clips* in the options, and they are saved
to the media folder of Home Assistant.

    <media folder>/imilab_ec2/<gateway>/2026-12-29/21-23-20.mp4
    <media folder>/imilab_ec2/<gateway>/2026-12-29/21-23-20.jpg

- Watch them with the [card](#a-card-for-the-clips) that comes with the integration,
  or under *Media*.
- A clip arrives a minute or two after the motion. It is named after the moment
  the video starts, which is about half a minute before the time of the motion
  that the sensor shows.
- When you turn this on, the clips that are still in the cloud are fetched as
  well, the newest first.
- One clip takes about 3 MB. Clips older than the days you have set are deleted;
  other files in these folders are left alone. Nothing is saved while less than
  2 GB is free on the disk.
- It costs no battery and does not disturb anybody who is watching: neither the
  camera nor the gateway is asked.
- With several cameras on one gateway, the clips of all of them are in one folder.
  The cloud does not say which camera it was.
- It is off by default. Turning it off again keeps what has been saved.

### People

The Xiaomi cloud looks at every clip and knows which ones show a person. The *Last
person* sensor has the time of the last one, and the card marks them in its list.
Use it instead of *Last motion* to be notified of people only, not of a cat or of
the rain. It is set once the cloud has looked at the clip, so it can be later than *Last
motion*, and somebody right in front of the camera can be missed. It works without saving the clips as well.

### A card for the clips

The integration brings a dashboard card along: a list of the motions with their
photos, the newest first. A click opens the photo, and a button below it plays the
clip. Nothing has to be installed for it. Add a *Manual* card to a dashboard:

```yaml
type: custom:imilab-ec2-clips-card
```

These options are there if you need them:

```yaml
type: custom:imilab-ec2-clips-card
title: Motion
number_of_events: 10      # shown at first; a button below the list shows more
cameras:                  # only these, under these names
  - folder: balcony       # the folder in the media folder, see above
    name: Balcony
media_dir: local          # if your media folder has another name in media_dirs
```

- New clips show up by themselves, within half a minute of being saved.
- The cameras record a plain picture. The card writes the date and time over it, a
  few seconds more or less; they are subtitles, so the player can turn them off.
- The card is added to the resources of your dashboards. If you keep those in YAML,
  it is loaded without them; reload the page without the cache (Ctrl+F5) after an
  update then.

A link can open one motion straight away: add `?clip=<folder>/<day>/<time>` to the
address of a dashboard page that has the card. Together with the photo it makes a
notification that opens what it is about. The *Last motion* sensor tells the end of
the clip, and the files are named after its start, 32 seconds earlier:

```yaml
triggers:
  - trigger: state
    entity_id: sensor.balcony_camera_last_motion
    to: null
conditions:             # nothing old after a restart
  - condition: template
    value_template: >
      {% set end = trigger.to_state.state | as_datetime(none) %}
      {{ end is not none and (now() - end).total_seconds() < 600 }}
actions:
  - variables:
      clip: >
        balcony/{{ (as_local(as_datetime(trigger.to_state.state))
        - timedelta(seconds=32)).strftime('%Y-%m-%d/%H-%M-%S') }}
  - delay: 15           # the photo is saved a few seconds after the sensor
  - action: notify.mobile_app_phone
    data:
      title: Motion on the balcony
      message: The camera has seen something
      data:
        image: "/media/local/imilab_ec2/{{ clip }}.jpg"
        clickAction: "/lovelace/cameras?clip={{ clip }}"
```

If the video is not saved yet, the photo is shown and the button waits for it.

## Settings

What the Mi Home app sets, as entities you can use in automations:

| Entity | |
|---|---|
| *Motion detection* | Off: nothing is recorded or reported, for example while you are at home |
| *Motion detection from*, *until* | The time of the day it is on |
| *Clip length* | 10 to 30 seconds; a shorter clip saves battery. The times of the clips are right for 30 seconds; with a shorter one they show a little too early |
| *Low battery level* | At which level the cameras report a low battery |
| *SD card status* | The state of the card in the gateway |
| *SD card size*, *SD card free space* | As the gateway says. Hardly anything free is normal, the oldest recordings make room |
| *SD card recordings*, *SD card oldest recording*, *SD card newest recording*, *SD card recorded time* | What is on the card; how far back it goes tells more than the free space. Counted a minute after the start and then every six hours, which does not wake the camera |

The gateway keeps these settings, so changing them does not wake the camera. They are
read every half an hour; a change made in Mi Home shows after that. Night vision is not
among them: the gateway does not take it over while the camera sleeps.

## The SD card

With an SD card in the gateway, everything the cameras record is on it as well, for
as long as there is room: with 64 GB that can be years. Find it under *Media* >
*IMILAB EC2 SD card*, sorted by camera, month and day.

- A recording starts to play after two or three seconds. The gateway sends it at the
  pace it was recorded, so you can't skip ahead before it has been played once.
- **Live video goes first.** The gateway can't do both at a time. While somebody
  watches the camera, its card can't be read; and whoever opens the camera ends the
  playing of a recording.
- It costs no battery, only the gateway is asked.
- It needs the internet in the same way as the live video: without it, it goes on for
  an hour and a half at most (see [Internet outages](#internet-outages)). The gateway records in the
  meantime, and you can look at it afterwards.

**Gaps are filled from the card.** What does not get to the cloud, for example while
the internet is down, is missing among the saved [motion clips](#motion-clips). If you
have them saved, the integration compares them with the card every six hours and 20
minutes after an outage, and fetches what is missing. It takes about half a minute for
each and gives way to anybody who wants to see something. It begins with the day before
you installed this version, not with all the years on the card.

## Internet outages

Every connection starts with a cloud call: the cloud signs the client key and
the gateway admits only a signed client. The video itself flows over the LAN.
Measured on a real gateway, that signature is **not single-use**: it keeps
opening the camera until the gateway rotates its own key, which it does
after about an hour and a half.

So the bundled go2rtc asks the cloud for fresh credentials every five minutes,
whether anybody watches or not, and uses the last ones when the cloud cannot be
reached. It costs the battery nothing: neither the camera nor the gateway is
asked. The credentials are remembered across restarts.

When the internet goes down, you can go on opening the cameras until the gateway
rotates its key. That can be a few minutes or an hour and a half, depending on when
it did so last. Whether a gateway without internet rotates its key at all is not
known. The cameras do **not** work without internet indefinitely as far as we know;
only the cloud can sign a new key.

The battery, the state of the cameras and the settings come from the gateway over
the LAN and do not need the internet.

The gateway device has a diagnostic sensor **P2P key since**: the time the
gateway started presenting its current key. Its history shows how often the
key rotates, which is how long the cameras would last offline. The log says
the same at INFO level (`P2P key rotated ... was in use for between ...`).

## Things that are the hardware, not bugs

* **A camera needs a few seconds to start.** Between 5 and 20 seconds have been
  seen for waking a battery camera and negotiating P2P. Give anything consuming
  these streams a generous timeout.
* **The gateway serves one client at a time.** Connecting from Home Assistant
  will drop the phone app out of live view, and vice versa. Do not test in a
  loop.
* **Still images never wake the camera.** Home Assistant asks camera entities
  for thumbnails; answering those by opening a stream would flatten a 5100 mAh
  battery in days. This integration only ever returns a frame it already had.
* **Audio is PCM A-law**, which does not fit in MP4. Record to MKV, or
  transcode.
* **The battery level can be hours old, or much older.** The camera reports it on
  its own roughly every four hours, and the gateway does not say when it last did.
  A camera that is off or flat keeps showing its last value. The attribute
  `may_be_outdated` tells when that is most likely the case, for one when the camera
  does not answer, and `level_unchanged_since` when the level last moved.
* **So the camera itself is asked for its level, once an hour, and that is the level
  the battery sensor shows.** The attribute `read_from_camera_at` says when the camera
  gave it; `level_from_gateway` is what the gateway shows meanwhile, for comparison. A
  question wakes the camera for about two seconds, some 50 seconds a day. Change how
  often under **Configure**, *Hours between battery readings*. 0 turns the regular
  readings off: the sensor then shows the level of the gateway, and a camera is asked
  only when it has been silent for an hour, and when it has just started to send
  video, which costs nothing. Without the miio token of the gateway a camera can't be
  asked, and the level is the gateway's as well.
* **The *Low battery* sensor is quicker.** The camera reports a low battery at once,
  whatever level is shown, and the integration looks for that every ten minutes. The
  sensor stays on until the camera has been on its charger. With several cameras on
  one gateway the report can't be told apart, and only the level counts.
* **The *Charging state* sensor tells the two apart:** *On battery*, *Charging*, and
  *Charged* once the camera is on its charger and the battery is full.
* **The *Charging* sensor means "on the charger".** It stays on when the battery
  is full, may be half an hour late, and is unknown for a camera nobody has heard
  from in two days.

## When a camera is gone

The gateway does not say when it loses a camera; it goes on listing it with the last
battery level. The *Status* sensor of the camera tells: it is *Offline* when it is off,
discharged, frozen or out of reach. If nothing has been heard from a camera for an
hour, it is asked whether it is there, and once more ten minutes later before the
sensor changes. Being asked wakes the camera for a second or two. This needs the
gateway's miio token.

**What was it like before it went?** The diary in the diagnostics (`journal`) says
what the camera last told: when it was last heard from, its battery level and whether
the camera said so itself or the gateway had it from before, its Wi-Fi level, the last
motion and the last video. The diagnostics also have the `readings` of each camera: its
battery, charging state and Wi-Fi with their times, the last 1000 of them. A level that
fell before the silence points at the battery; a full one at a camera that hangs or
has lost its gateway.

The attribute `last_checked` says when that was last known, and `offline_since` when
the camera was first found to be gone. The *Status* of the gateway has both as well.

**How well do the camera and its gateway hear each other?** The sensor *WiFi signal*
says how strongly the camera hears its gateway: *Strong* from -50 dBm up, *Medium* down
to -70 dBm, *Weak* below that. These are the three steps the gateway makes of what the
camera measures; the attribute `level` is the number behind it, 1, 2 or 3, the lower
the better. The Mi Home app shows no signal picture at all where it is weak.

What counts is what the camera reports while it is awake, which is when it sends
video: a camera that is woken only to be asked can report *Strong* where it has *Weak*
as soon as somebody watches it. So the sensor keeps the level the camera gave while it
was awake, with its time in `read_at`, and changes when the camera is next watched;
`last_reported_level` is what it reported last, awake or not. Until a camera has been
watched once, the sensor shows that. A camera that is at *Weak* is the one that will
go missing. The diagnostic sensor
*Answer time* says how long the camera took to answer when it was last asked for its
battery. A camera that is asleep answers in a second or two, one that is sending video
in a tenth of that. More, or a sensor that is unavailable because the question went
unanswered, points at a poor connection between the two. The camera is asked once and
has 15 seconds to answer: the gateway counts questions a sleeping camera has not got
round to, and drops the camera from its Wi-Fi at the sixth, so asking again at once
would work against a camera that is only slow. The `readings` in the diagnostics keep
all of it, lost questions included (`no answer`), and `gateway_calls` counts how often
the gateway itself left a request unanswered, for comparison.

**Did the gateway restart?** Its *Status* has the attribute `started_at`, and the diary
gets a line with the time whenever the gateway is found to have started anew.

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.balcony_camera_status
    from: "on"          # once, and not again after a restart
    to: "off"
actions:
  - action: notify.mobile_app_phone
    data:
      title: The balcony camera does not answer
      message: Turn it off and on with its button, or charge it.
```

## When a stream does not start

Every failure is written to the Home Assistant log as a warning that says what
failed and in what state the gateway and the camera are, for example:

> Balcony camera: the gateway accepted the connection, but the camera sent no
> video. Gateway: online at 192.168.1.20. Camera: battery 100 % when it last
> reported, last motion 2026-11-10 18:30, no video since Home Assistant started.
> The camera is most likely off, discharged or out of range of the gateway.

A viewer that keeps retrying does not repeat the warning; it comes back after an
hour, or as soon as the reason changes. When streams start and stop, and when
the battery level or the state of the gateway changes, is logged at INFO level.

The same is available as two diagnostic sensors, whose history shows when
things went wrong:

* **Stream status** on the camera: how the last attempt to open it ended, with
  the reason, the advice and the original error as attributes, together with the
  answer to the wake-up call and whatever the gateway said on its own. It is
  unknown until somebody opens the camera, because finding out would wake it.
* **Status** on the gateway: online, reachable only through the cloud, or
  offline.

### Cameras protected in Mi Home

If the camera asks for a passcode or a fingerprint in the Mi Home app, the Xiaomi
cloud issues no stream credentials and the stream status is *Protected in Mi
Home, passcode needed*. Either turn the protection off, or enter the passcode
under ⋮ → **Reconfigure** on the integration entry.

### Pause after repeated failures

After three attempts in a row without any video, the camera is left alone for a
minute, then for two, and later for up to five. A viewer left open would otherwise
keep trying to wake it, which costs battery. The *Stream status* attribute
`next_attempt_after` says when it may be tried again; the *Allow viewing*
button ends the pause at once, for example after charging the camera.

## When the battery drains quickly

**A viewer that never hangs up is the first thing to rule out.** The connection
can outlive the picture: one camera went on streaming for 74 minutes after its
card had been hidden, with nobody watching. This guards against it:

* **A time limit.** The camera is stopped after 5 minutes, for everybody and for
  external players such as Kodi as well. Change it under **Configure** on the
  integration entry; 0 turns it off. The players stay connected and show a message
  that the time is up, in English or Slovak. It does not use the battery, however
  long it is left open. To go on watching, close the picture for a moment and open
  it again.
* **The *Allow viewing* button** of each camera brings the video back without
  closing the picture. The camera needs a few seconds to wake up, and the message
  says so meanwhile. While the camera is running, the button starts the time limit
  again. If a switch shows your camera card, press the button from an automation
  when the switch turns on. Do not press it from anything that runs by itself, or
  the time limit protects nothing.
* **The *Stop stream* button** of each camera stops it at once. Whoever is still
  watching gets a message instead of the picture. If a switch shows and hides the
  camera card, press the button when it turns off:

  ```yaml
  triggers:
    - trigger: state
      entity_id: input_boolean.show_balcony_camera
      to: "off"
  actions:
    - action: button.press
      target:
        entity_id: button.balcony_camera_stop_stream
  ```

  The action `imilab_ec2.stop_stream` does the same for a camera entity. With
  `keep_players: true` it leaves players on other devices alone, so closing the
  picture in Home Assistant does not end the one in Kodi.

After its last viewer has left, a camera keeps running for another 10 seconds.
Kodi opens every stream twice, and this lets the second one join the first.

The battery sensor also has the attribute `last_sign_of_life`.
The gateway goes on reporting the last level it got, so a camera that went quiet
at 100 % shows 100 % for weeks; after two days of silence the log says so. The
diagnostics contain a `journal` of what happened to the cameras, kept across
restarts, and a `motion_history` with the number of motion events per day.

Download the diagnostics (integration entry → ⋮ → **Download diagnostics**).
The `journal` lists when each stream started and stopped, so you can see how long
the camera was kept awake. The `go2rtc` section has the details since Home
Assistant last started, up to 400 lines.

## Credits

The protocol work behind this — the captured command sequence, the `mac`
parameter, the quality mapping and the video decryption format — was done by
reverse-engineering the official app's own traffic and is offered upstream as
go2rtc PR #2446.
