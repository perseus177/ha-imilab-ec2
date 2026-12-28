"""Whether a camera is on its charger."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .camera import camera_device_info
from .coordinator import Ec2Coordinator, Ec2RuntimeData


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    async_add_entities(Ec2ChargingSensor(data, slug) for slug in data.coordinator.data)


class Ec2ChargingSensor(CoordinatorEntity[Ec2Coordinator], BinarySensorEntity):
    """On while the camera is on its charger, a full battery included.

    Unknown for a camera nobody has heard from in days: the gateway goes on
    reporting what the camera said last, and one that went quiet on its charger
    would be "charging" for weeks.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    def __init__(self, data: Ec2RuntimeData, slug: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_charging"

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self.coordinator.data.get(self._slug)
        )

    @property
    def is_on(self) -> bool | None:
        camera = self.coordinator.data.get(self._slug)
        if camera is None or self.coordinator.is_silent(self._slug):
            return None
        return camera.charging
