"""Settings with a few choices: the length of the clips, the low battery level."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import Ec2Coordinator, Ec2RuntimeData
from .entity import Ec2SettingEntity
from .sensor import gateway_device_info
from .settings import CLIP_LENGTHS, THRESHOLDS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    async_add_entities(
        [
            *(
                Ec2ClipLengthSelect(data, slug, "clip_length")
                for slug in data.coordinator.data
            ),
            Ec2LowBatteryLevelSelect(data, entry.title),
        ]
    )


def _options(choices: tuple[int, ...], current: int | None, unit: str) -> list[str]:
    """The choices of the app, and whatever else is set."""
    values = {*choices, *(() if current is None else (current,))}
    return [f"{value} {unit}" for value in sorted(values)]


class Ec2ClipLengthSelect(Ec2SettingEntity, SelectEntity):
    """How long the camera records on motion; shorter saves battery."""

    @property
    def available(self) -> bool:
        return super().available and self.current_option is not None

    @property
    def options(self) -> list[str]:
        return _options(CLIP_LENGTHS, self._settings.clip_length(self._slug), "s")

    @property
    def current_option(self) -> str | None:
        length = self._settings.clip_length(self._slug)
        return None if length is None else f"{length} s"

    async def async_select_option(self, option: str) -> None:
        await self._settings.async_set_clip_length(self._camera, int(option.split()[0]))
        self.coordinator.async_update_listeners()


class Ec2LowBatteryLevelSelect(CoordinatorEntity[Ec2Coordinator], SelectEntity):
    """At which level the cameras of a gateway report a low battery."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "low_battery_level"

    def __init__(self, data: Ec2RuntimeData, title: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._title = title
        self._attr_unique_id = f"{data.gateway_id}_low_battery_level"

    @property
    def device_info(self) -> DeviceInfo:
        return gateway_device_info(self._data, self._title)

    @property
    def available(self) -> bool:
        return super().available and self.current_option is not None

    @property
    def options(self) -> list[str]:
        return _options(THRESHOLDS, self.coordinator.settings.threshold, "%")

    @property
    def current_option(self) -> str | None:
        level = self.coordinator.settings.threshold
        return None if level is None else f"{level} %"

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.settings.async_set_threshold(int(option.split()[0]))
        self.coordinator.async_update_listeners()
