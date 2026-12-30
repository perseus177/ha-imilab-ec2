"""Turns the motion detection of a camera on and off."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import Ec2RuntimeData
from .entity import Ec2SettingEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    async_add_entities(
        Ec2MotionDetectionSwitch(data, slug, "motion_detection")
        for slug in data.coordinator.data
    )


class Ec2MotionDetectionSwitch(Ec2SettingEntity, SwitchEntity):
    """Off: the camera neither records nor reports motion, and saves battery."""

    @property
    def is_on(self) -> bool | None:
        return self._settings.monitoring(self._slug)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        await self._settings.async_set_monitoring(self._camera, on)
        self.coordinator.async_update_listeners()
