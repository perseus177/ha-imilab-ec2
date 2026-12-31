"""IMILAB / Mijia EC2 cameras."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .alive import Alive
from .auth import TokenRenewer
from .backfill import Backfill
from .card import SdCard
from .const import (
    CONF_API_LISTEN,
    CONF_BATTERY_CHECK,
    CONF_CAMERAS,
    CONF_COUNTRY,
    CONF_GATEWAY_DID,
    CONF_GATEWAY_HOST,
    CONF_GATEWAY_TOKEN,
    CONF_KEEP_CLIPS,
    CONF_MAX_VIEWING,
    CONF_PASS_TOKEN,
    CONF_PASSCODE,
    CONF_RTSP_LISTEN,
    CONF_USER_ID,
    CONF_WEBRTC_LISTEN,
    DEFAULT_API_LISTEN,
    DEFAULT_BATTERY_CHECK,
    DEFAULT_KEEP_CLIPS,
    DEFAULT_MAX_VIEWING,
    DEFAULT_RTSP_LISTEN,
    DEFAULT_WEBRTC_LISTEN,
    DOMAIN,
    GATEWAY_MODEL,
    TOKEN_CHECK_INTERVAL,
)
from .coordinator import CloudSource, Ec2Coordinator, Ec2RuntimeData, static_camera
from .go2rtc_manager import (
    SIGNAL_STREAM,
    Go2rtcError,
    Go2rtcManager,
    build_streams,
    shared_options,
)
from .journal import Journal, journal_store
from .media_source import CardView
from .miio import MiioError, MiioGateway
from .people import People, ws_people
from .recordings import Recordings
from .xiaomi_cloud import XiaomiCloud

_LOGGER = logging.getLogger(__name__)

# Seconds between attempts to get go2rtc going; the last one repeats.
GO2RTC_RETRIES = (60, 120, 300, 600)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CARD_URL = f"/{DOMAIN}/clips-card.js"

type Ec2ConfigEntry = ConfigEntry[Ec2RuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Bring the dashboard card for the motion clips along."""
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                CARD_URL, str(Path(__file__).parent / "www" / "clips-card.js"), True
            )
        ]
    )
    websocket_api.async_register_command(hass, ws_people)
    hass.http.register_view(CardView(hass))
    # Browsers keep the file, so its address has to change with every version.
    integration = await async_get_integration(hass, DOMAIN)
    await _async_add_card(hass, f"{CARD_URL}?v={integration.version}")
    return True


async def _async_add_card(hass: HomeAssistant, url: str) -> None:
    """Have the dashboards load the card.

    As a dashboard resource it is loaded once Home Assistant has started, and a
    new version reaches the browsers at once. An extra module is written into the
    start page, which they keep, and is loaded alongside Home Assistant itself.
    """
    lovelace = hass.data.get("lovelace")
    resources = getattr(lovelace, "resources", None)
    if resources is None and isinstance(lovelace, dict):  # before 2025.2
        resources = lovelace.get("resources")
    if not hasattr(resources, "async_create_item"):
        # The resources are kept in YAML, which is not ours to change.
        add_extra_js_url(hass, url)
        return
    await resources.async_get_info()  # loads them
    data = {"res_type": "module", "url": url}
    for item in resources.async_items():
        if item.get("url", "").split("?")[0] == CARD_URL:
            if item["url"] != url:
                await resources.async_update_item(item["id"], data)
            return
    await resources.async_create_item(data)


async def async_setup_entry(hass: HomeAssistant, entry: Ec2ConfigEntry) -> bool:
    """Set up one gateway."""
    host = entry.data[CONF_GATEWAY_HOST]

    # The miio token is optional: without it we cannot read sensor state, but
    # streaming works regardless, and that is the point of the integration.
    token = entry.data.get(CONF_GATEWAY_TOKEN) or ""
    gateway = MiioGateway(host, token) if token else None

    fallback = [
        static_camera(camera["mac"], camera.get("name", camera["mac"]))
        for camera in entry.data.get(CONF_CAMERAS, [])
    ]
    # The cloud relays get_camera_list to gateways that reject their local
    # token, and it is the only record of when motion happened.
    session = async_create_clientsession(hass)
    cloud = CloudSource(
        cloud_factory=lambda: XiaomiCloud(session),
        credentials=lambda: (entry.data[CONF_USER_ID], entry.data[CONF_PASS_TOKEN]),
        # Entries from before the region was stored: mainland China is both
        # the app's default and the bare API host.
        country=entry.data.get(CONF_COUNTRY) or "cn",
        did=str(entry.data[CONF_GATEWAY_DID]),
        passcode=entry.data.get(CONF_PASSCODE),
    )
    journal = Journal(journal_store(hass, entry.entry_id))
    await journal.async_load()
    coordinator = Ec2Coordinator(
        hass,
        host,
        gateway,
        fallback,
        gateway_did=entry.data.get(CONF_GATEWAY_DID),
        cloud=cloud,
        gateway_name=entry.title,
        config_entry=entry,
        journal=journal,
    )
    await coordinator.async_config_entry_first_refresh()

    # go2rtc is a singleton shared by every gateway entry: one process, one
    # config file, one set of ports.
    manager = _async_get_manager(hass)
    options = shared_options(hass, entry)
    manager.api_listen = options.get(CONF_API_LISTEN, DEFAULT_API_LISTEN)
    manager.rtsp_listen = options.get(CONF_RTSP_LISTEN, DEFAULT_RTSP_LISTEN)
    manager.webrtc_listen = options.get(CONF_WEBRTC_LISTEN, DEFAULT_WEBRTC_LISTEN)
    manager.max_viewing = int(options.get(CONF_MAX_VIEWING, DEFAULT_MAX_VIEWING))

    gateway_id = f"gateway_{entry.data[CONF_GATEWAY_DID]}"
    # The cameras hang off the gateway (`via_device`), so the gateway has to
    # exist first; Home Assistant refuses a link to a device it does not know.
    gateway_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, gateway_id)},
        # "gateway" in the name and the model, so it is never mistaken for the
        # camera it serves.
        name=f"{entry.title} gateway",
        manufacturer="IMILAB / Xiaomi",
        model="EC2 gateway",
        model_id=GATEWAY_MODEL,
    )

    entry.runtime_data = Ec2RuntimeData(
        coordinator=coordinator,
        go2rtc=manager,
        gateway_id=gateway_id,
        lan_host=host_ip_for_players(hass, host),
        gateway_device_id=gateway_device.id,
    )

    # The options are shared and can change without this gateway being reloaded,
    # so they are read each time.
    recordings = Recordings(
        hass,
        entry,
        coordinator,
        cloud,
        days=lambda: int(
            shared_options(hass, entry).get(CONF_KEEP_CLIPS, DEFAULT_KEEP_CLIPS)
        ),
    )
    entry.runtime_data.recordings = recordings
    people = People(hass, entry, coordinator, cloud)
    entry.runtime_data.people = people
    cards = {
        slug: SdCard(hass, manager, camera.mac)
        for slug, camera in coordinator.data.items()
    }
    entry.runtime_data.cards = cards
    for card in cards.values():
        entry.async_on_unload(card.async_cancel)
    backfill = Backfill(hass, entry, coordinator, recordings, cards)
    entry.runtime_data.backfill = backfill

    def battery_hours() -> int:
        """Hours between the battery readings, 0 where a camera can't be asked."""
        if gateway is None:
            return 0
        options = shared_options(hass, entry)
        return int(options.get(CONF_BATTERY_CHECK, DEFAULT_BATTERY_CHECK))

    coordinator.battery_hours = battery_hours
    alive = Alive(hass, entry, coordinator, gateway, every=battery_hours)
    entry.runtime_data.alive = alive

    # Before go2rtc starts, so that no stream event is missed.
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_STREAM, coordinator.async_stream_event)
    )

    # Renew the account token by ourselves whenever it goes stale, the way the
    # Xiaomi Cloud Map Extractor does: log in again rather than raise a dialog.
    async def _async_after_renewal() -> None:
        """A fresh token is stored -- push it into go2rtc and reconnect."""
        await _async_rebuild_go2rtc(hass)
        await manager.async_stop()
        try:
            await manager.async_start()
        except Go2rtcError as err:
            _LOGGER.warning("go2rtc did not start with the new token: %s", err)

    renewer = TokenRenewer(hass, entry, _async_after_renewal)
    entry.runtime_data.renewer = renewer
    # go2rtc sees the refusal first; let it pull the trigger.
    manager.on_auth_failure = renewer.async_check

    try:
        await _async_start_go2rtc(hass, manager)
    except Go2rtcError as err:
        # Only the video needs it. The battery, the state of the cameras and
        # the settings come from the gateway, so they must not wait for a
        # download that fails while the internet is down.
        _LOGGER.warning(
            "%s: no video for now, go2rtc did not start: %s. Everything else "
            "works; trying again in the background",
            entry.title,
            err,
        )
        entry.async_create_background_task(
            hass,
            _async_keep_starting_go2rtc(hass, manager),
            f"{DOMAIN} start go2rtc {entry.title}",
        )

    # Catch a rotation before anybody notices the cameras are dark. A
    # coroutine function, not a lambda: Home Assistant runs a plain function
    # that is not marked @callback in a worker thread, and creating a task
    # from there is not allowed.
    async def _async_periodic_token_check(_now: datetime) -> None:
        await renewer.async_check()

    entry.async_on_unload(
        async_track_time_interval(
            hass,
            _async_periodic_token_check,
            timedelta(seconds=TOKEN_CHECK_INTERVAL),
        )
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(coordinator.async_add_listener(recordings.async_check))
    entry.async_on_unload(coordinator.async_add_listener(people.async_check))
    entry.async_on_unload(coordinator.async_add_listener(backfill.async_check))
    for card in cards.values():
        entry.async_on_unload(coordinator.async_add_listener(card.async_keep_listed))
    entry.async_on_unload(coordinator.async_add_listener(alive.async_check))
    recordings.async_check()
    people.async_check()
    alive.async_check()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: Ec2ConfigEntry) -> bool:
    """Unload a gateway, stopping go2rtc once the last one goes."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False

    remaining = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id and other.state.recoverable
    ]
    if remaining:
        await _async_rebuild_go2rtc(hass, skip_entry_id=entry.entry_id)
    else:
        manager = _async_get_manager(hass)
        await manager.async_stop()
        store = hass.data.pop(DOMAIN, None) or {}
        if (forget_shutdown := store.get("forget_shutdown")) is not None:
            forget_shutdown()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: Ec2ConfigEntry) -> None:
    """Take the diary along when a gateway is removed for good."""
    await journal_store(hass, entry.entry_id).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: Ec2ConfigEntry) -> None:
    """Re-render the go2rtc config when options change.

    The options are about the one go2rtc, so every gateway gets the same ones.
    Otherwise the gateway that happens to be set up last would decide after a
    restart.
    """
    copied = hass.data.setdefault(DOMAIN, {}).setdefault("options_copied", set())
    if entry.entry_id in copied:
        # From another gateway, whose reload has taken care of go2rtc.
        copied.discard(entry.entry_id)
        return
    for other in hass.config_entries.async_entries(DOMAIN):
        if not entry.options or dict(other.options) == dict(entry.options):
            continue
        if other.state is ConfigEntryState.LOADED:
            copied.add(other.entry_id)
        hass.config_entries.async_update_entry(other, options=dict(entry.options))
    await hass.config_entries.async_reload(entry.entry_id)


def _async_get_manager(hass: HomeAssistant) -> Go2rtcManager:
    """The one go2rtc process, created on first use."""
    store = hass.data.setdefault(DOMAIN, {})
    if "go2rtc" not in store:
        manager = Go2rtcManager(hass, Path(hass.config.path(DOMAIN)))
        store["go2rtc"] = manager

        # Home Assistant does not unload entries when it shuts down, and a child
        # process outlives it. Where only Home Assistant restarts and not the
        # whole container, the old go2rtc then kept the ports and the new one
        # served nothing (#4).
        async def _async_shutdown(_event: Event) -> None:
            store.pop("forget_shutdown", None)
            await manager.async_stop()

        store["forget_shutdown"] = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, _async_shutdown
        )
    return store["go2rtc"]


async def _async_start_go2rtc(hass: HomeAssistant, manager: Go2rtcManager) -> None:
    """Have go2rtc on disk, configured and running."""
    await manager.async_ensure_binary()
    await _async_rebuild_go2rtc(hass)
    await manager.async_start()


async def _async_keep_starting_go2rtc(
    hass: HomeAssistant, manager: Go2rtcManager
) -> None:
    """Try until go2rtc runs."""
    attempt = 0
    while True:
        await asyncio.sleep(GO2RTC_RETRIES[min(attempt, len(GO2RTC_RETRIES) - 1)])
        attempt += 1
        try:
            await _async_start_go2rtc(hass, manager)
        except Go2rtcError as err:
            _LOGGER.debug("go2rtc still does not start: %s", err)
        else:
            _LOGGER.info("go2rtc is running, the video is back")
            return


async def _async_rebuild_go2rtc(
    hass: HomeAssistant, skip_entry_id: str | None = None
) -> None:
    """Render go2rtc.yaml from every loaded gateway entry.

    Every camera gets all three qualities. The HD stream backs the Home
    Assistant camera entity; the others exist for external players -- the Kodi
    IPTV playlist points at them by name, so the naming is a contract.
    """
    manager = _async_get_manager(hass)
    accounts: dict[str, str] = {}
    passcodes: dict[str, str] = {}
    streams = []

    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == skip_entry_id:
            continue
        data = getattr(entry, "runtime_data", None)
        if data is None:
            continue
        accounts[entry.data[CONF_USER_ID]] = entry.data[CONF_PASS_TOKEN]
        if passcode := entry.data.get(CONF_PASSCODE):
            passcodes[str(entry.data[CONF_GATEWAY_DID])] = passcode
        streams.extend(
            build_streams(
                user_id=entry.data[CONF_USER_ID],
                gateway_host=entry.data[CONF_GATEWAY_HOST],
                gateway_did=entry.data[CONF_GATEWAY_DID],
                cameras=list(data.coordinator.data.values()),
                region=entry.data.get(CONF_COUNTRY) or "",
            )
        )

    await manager.async_write_config(accounts, streams, passcodes)
    await manager.async_apply(streams)


def host_ip_for_players(hass: HomeAssistant, gateway_host: str) -> str:
    """The address external players should use to reach our RTSP port.

    Home Assistant runs host-networked here, so go2rtc listens on the same LAN
    address as Home Assistant itself. Fall back to the configured internal URL
    when we cannot work it out.
    """
    try:
        from homeassistant.helpers.network import get_url

        url = get_url(hass, allow_external=False, allow_ip=True)
        return url.split("://", 1)[-1].rsplit(":", 1)[0]
    except Exception:  # noqa: BLE001 - best effort only
        return gateway_host


__all__ = ["MiioError", "async_setup_entry", "async_unload_entry"]
