"""When a camera watches for motion."""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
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
        entity(data, slug, key)
        for slug in data.coordinator.data
        for entity, key in (
            (Ec2MonitoringStart, "monitoring_start"),
            (Ec2MonitoringEnd, "monitoring_end"),
        )
    )


class Ec2MonitoringStart(Ec2SettingEntity, TimeEntity):
    """From when on it does."""

    @property
    def native_value(self) -> time | None:
        return self._settings.start(self._slug)

    async def async_set_value(self, value: time) -> None:
        await self._settings.async_set_start(self._camera, value)
        self.coordinator.async_update_listeners()


class Ec2MonitoringEnd(Ec2SettingEntity, TimeEntity):
    """Until when it does; before the start means the next morning."""

    @property
    def native_value(self) -> time | None:
        return self._settings.end(self._slug)

    async def async_set_value(self, value: time) -> None:
        await self._settings.async_set_end(self._camera, value)
        self.coordinator.async_update_listeners()
