"""What the entities for the settings of a camera have in common."""

from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .camera import camera_device_info
from .coordinator import Ec2Coordinator, Ec2RuntimeData
from .miio import CameraInfo
from .settings import GatewaySettings


class Ec2SettingEntity(CoordinatorEntity[Ec2Coordinator]):
    """One setting of one camera."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, data: Ec2RuntimeData, slug: str, key: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._slug = slug
        self._attr_translation_key = key
        self._attr_unique_id = f"{slug}_{key}"

    @property
    def _camera(self) -> CameraInfo:
        return self.coordinator.data[self._slug]

    @property
    def _settings(self) -> GatewaySettings:
        return self.coordinator.settings

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self.coordinator.data.get(self._slug)
        )

    @property
    def available(self) -> bool:
        return super().available and self._settings.monitoring(self._slug) is not None
