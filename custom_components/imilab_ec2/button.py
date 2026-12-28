"""A button that ends every stream of a camera.

Closing the picture is not always enough: a phone that is locked or switched to
another app right after that can keep the connection, and with it the camera,
going for hours. Press this from an automation when the viewing is over.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .camera import camera_device_info
from .coordinator import Ec2RuntimeData
from .go2rtc_manager import Go2rtcError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    async_add_entities(
        Ec2StopStreamButton(data, slug) for slug in data.coordinator.data
    )


class Ec2StopStreamButton(ButtonEntity):
    """Ends the streams of one camera, whoever watches them."""

    _attr_has_entity_name = True
    _attr_translation_key = "stop_stream"

    def __init__(self, data: Ec2RuntimeData, slug: str) -> None:
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_stop_stream"

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self._data.coordinator.data.get(self._slug)
        )

    async def async_press(self) -> None:
        try:
            await self._data.go2rtc.async_stop_camera(self._slug)
        except Go2rtcError as err:
            raise HomeAssistantError(f"Could not stop the stream: {err}") from err
