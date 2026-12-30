"""Whether a camera answers, is on its charger, and should be there."""

from __future__ import annotations

from typing import Any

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
    async_add_entities(
        sensor(data, slug)
        for slug in data.coordinator.data
        for sensor in (Ec2ChargingSensor, Ec2LowBatterySensor, Ec2AnswersSensor)
    )


class Ec2CameraBinarySensor(CoordinatorEntity[Ec2Coordinator], BinarySensorEntity):
    """Something a camera is or is not."""

    _attr_has_entity_name = True
    _key: str

    def __init__(self, data: Ec2RuntimeData, slug: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_{self._key}"

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self.coordinator.data.get(self._slug)
        )


class Ec2ChargingSensor(Ec2CameraBinarySensor):
    """On while the camera is on its charger, a full battery included.

    Unknown for a camera nobody has heard from in days: the gateway goes on
    reporting what the camera said last, and one that went quiet on its charger
    would be "charging" for weeks.
    """

    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING
    _key = "charging"

    @property
    def is_on(self) -> bool | None:
        camera = self.coordinator.data.get(self._slug)
        if camera is None or self.coordinator.is_silent(self._slug):
            return None
        return camera.charging


class Ec2LowBatterySensor(Ec2CameraBinarySensor):
    """On from the moment the camera reports a low battery until it is charged.

    The camera says so at once, while its level can be hours or weeks old.
    """

    _attr_device_class = BinarySensorDeviceClass.BATTERY
    _attr_translation_key = "low_battery"
    _key = "low_battery"

    @property
    def is_on(self) -> bool | None:
        low = self.coordinator.battery(self._slug).low
        # A camera that went quiet may well be flat by now.
        return None if low is False and self.coordinator.is_silent(self._slug) else low

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # The report belongs to the gateway, not to one of its cameras.
        if len(self.coordinator.data) != 1:
            return {}
        return {"last_reported": self.coordinator.last_low_battery}


class Ec2AnswersSensor(Ec2CameraBinarySensor):
    """Off when the camera is dead, although the gateway goes on listing it."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "answers"
    _key = "answers"

    @property
    def is_on(self) -> bool | None:
        return self._data.alive.state(self._slug) if self._data.alive else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        alive = self._data.alive
        return {
            "last_sign_of_life": self.coordinator.last_heard(self._slug),
            "last_checked": alive.last_checked(self._slug) if alive else None,
            "offline_since": self.coordinator.journal.offline.get(self._slug),
        }
