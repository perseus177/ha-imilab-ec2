"""Diagnostics download for an EC2 gateway entry.

Everything needed to tell a broken account, a silent gateway and a broken
stream apart, in one file a user can attach to an issue -- without any
credential in it.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import Ec2ConfigEntry
from .const import (
    CONF_GATEWAY_TOKEN,
    CONF_PASS_TOKEN,
    CONF_PASSCODE,
    CONF_PASSWORD,
    CONF_USER_ID,
    CONF_USERNAME,
)

TO_REDACT = {
    CONF_PASS_TOKEN,
    CONF_PASSCODE,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_USER_ID,
    CONF_GATEWAY_TOKEN,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: Ec2ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for one gateway entry."""
    data: dict[str, Any] = {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        # Present or not matters more than the value, which stays private.
        "has_pass_token": bool(entry.data.get(CONF_PASS_TOKEN)),
        "has_gateway_token": bool(entry.data.get(CONF_GATEWAY_TOKEN)),
        "has_passcode": bool(entry.data.get(CONF_PASSCODE)),
        "has_credentials": bool(entry.data.get(CONF_PASSWORD)),
        "user_id_set": bool(entry.data.get(CONF_USER_ID)),
    }

    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        # Setup failed; the entry's own state and reason say why.
        data["state"] = str(entry.state)
        data["reason"] = entry.reason
        return data

    coordinator = runtime.coordinator
    manager = runtime.go2rtc
    data["gateway"] = {
        "live": coordinator.live,
        "last_update_success": coordinator.last_update_success,
        "state": coordinator.gateway_state,
        **coordinator.gateway_info,
        "started_at": boot.isoformat()
        if (boot := coordinator.journal.gateway_boot)
        else None,
        "last_error": coordinator.last_error,
        "diagnosis": coordinator.diagnosis,
        "source": coordinator.source,
        "cloud_error": coordinator.cloud_error,
        "last_motion": coordinator.last_motion.isoformat()
        if coordinator.last_motion
        else None,
        "last_event": coordinator.last_event,
        "event_reply": str(coordinator.event_reply)[:2000],
        "cameras": [asdict(camera) for camera in (coordinator.data or {}).values()],
    }
    data["streams"] = {
        slug: coordinator.stream_attributes(slug) for slug in coordinator.data or {}
    }
    data["journal"] = list(coordinator.journal.lines)
    data["signs_of_life"] = {
        slug: heard.isoformat() if (heard := coordinator.last_heard(slug)) else None
        for slug in coordinator.data or {}
    }
    data["batteries"] = {
        slug: {**record.dump(), "may_be_outdated": coordinator.battery_outdated(slug)}
        for slug, record in coordinator.journal.batteries.items()
    }
    data["readings"] = {
        slug: list(items) for slug, items in coordinator.journal.readings.items()
    }
    data["motion_history"] = await coordinator.async_motion_history()
    data["clips"] = runtime.recordings.diagnostics() if runtime.recordings else None
    data["people"] = runtime.people.diagnostics() if runtime.people else None
    data["backfill"] = runtime.backfill.diagnostics() if runtime.backfill else None
    data["alive"] = runtime.alive.diagnostics() if runtime.alive else None
    data["settings"] = coordinator.settings.diagnostics()
    data["go2rtc"] = {
        "pid": manager.pid,
        "restarts": manager.restarts,
        "max_viewing": manager.max_viewing,
        "last_exit_code": manager.last_exit_code,
        "api_listen": manager.api_listen,
        "rtsp_listen": manager.rtsp_listen,
        "webrtc_listen": manager.webrtc_listen,
        # Already redacted as it was read.
        "output": list(manager.output),
    }
    data["p2p_keys"] = {
        did: {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in state.items()
        }
        for did, state in manager.p2p.items()
    }
    data["p2p_probe"] = await coordinator.async_p2p_probe()
    renewer = runtime.renewer
    data["account"] = {
        "needs_user": getattr(renewer, "needs_user", None),
    }
    return data
