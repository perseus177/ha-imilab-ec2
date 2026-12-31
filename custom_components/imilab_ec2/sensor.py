"""Battery, wifi and last-motion sensors for each camera.

All of it comes from the gateway (locally or relayed by the cloud) and from the
cloud's event list -- never from the camera itself, so reading it costs the
battery nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfInformation,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .camera import camera_device_info
from .const import CONF_GATEWAY_DID, DOMAIN, GATEWAY_MODEL
from .coordinator import GATEWAY, GATEWAY_STATES, Ec2Coordinator, Ec2RuntimeData
from .go2rtc_manager import SIGNAL_P2P
from .miio import CHARGE_STATES, WIFI_STRENGTH, CameraInfo
from .settings import SD_STATES
from .stream_health import STATES


@dataclass(frozen=True, kw_only=True)
class Ec2SensorDescription(SensorEntityDescription):
    """How to read one sensor from the coordinator."""

    value: Callable[[Ec2Coordinator, CameraInfo | None], Any]
    attributes: Callable[[Ec2Coordinator, CameraInfo | None], dict[str, Any]] | None = (
        None
    )


SENSORS: tuple[Ec2SensorDescription, ...] = (
    Ec2SensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda _c, camera: camera.battery if camera else None,
        # Raw fields from the gateway; the charging sensor interprets the first.
        attributes=lambda c, camera: (
            {
                "battery_status": camera.battery_status,
                "power": camera.power,
                # The gateway keeps showing the last level it got.
                "last_sign_of_life": c.last_heard(camera.slug),
                "level_unchanged_since": c.battery(camera.slug).level_since,
                # When the camera itself last said the level.
                "read_from_camera_at": c.battery(camera.slug).asked_at,
                # What the gateway shows, of unknown age; for comparison.
                "level_from_gateway": c.gateway_level.get(camera.slug),
                "may_be_outdated": c.battery_outdated(camera.slug),
            }
            if camera
            else {}
        ),
    ),
    Ec2SensorDescription(
        key="wifi",
        translation_key="wifi",
        # The signal of the gateway as the camera hears it while it is awake, in
        # the three steps the gateway makes of it; see Ec2Coordinator.signal.
        # `level` is the number behind it, `read_at` when the camera said so,
        # `last_reported_level` what it reported last, awake or not.
        device_class=SensorDeviceClass.ENUM,
        options=list(WIFI_STRENGTH.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c, camera: (
            WIFI_STRENGTH.get(c.signal(camera)[0]) if camera else None
        ),
        attributes=lambda c, camera: (
            {
                "level": c.signal(camera)[0],
                "read_at": c.signal(camera)[1],
                "last_reported_level": camera.wifi,
            }
            if camera
            else {}
        ),
    ),
    Ec2SensorDescription(
        key="charging_state",
        translation_key="charging_state",
        # More than the charging sensor says: whether the battery is still being
        # charged or is full. Unknown for a camera nobody has heard from in
        # days, like that one.
        device_class=SensorDeviceClass.ENUM,
        options=list(CHARGE_STATES.values()),
        value=lambda c, camera: (
            CHARGE_STATES.get(camera.battery_status)
            if camera and not c.is_silent(camera.slug)
            else None
        ),
    ),
    Ec2SensorDescription(
        key="answer_time",
        translation_key="answer_time",
        # How long the camera took to answer when it was last asked for its
        # battery. Finer than the Wi-Fi level: a camera that is asleep needs a
        # second or two, more means that it and its gateway hear each other
        # badly. Unavailable while it does not answer.
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c, camera: (
            c.last_answer(camera.slug).get("seconds") if camera else None
        ),
        attributes=lambda c, camera: (
            {"asked_at": answer["asked_at"]}
            if camera and (answer := c.last_answer(camera.slug))
            else {}
        ),
    ),
    Ec2SensorDescription(
        key="last_motion",
        translation_key="last_motion",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda coordinator, _camera: coordinator.last_motion,
        attributes=lambda coordinator, _camera: {
            "event_type": (coordinator.last_event or {}).get("key")
        },
    ),
    Ec2SensorDescription(
        key="last_person",
        translation_key="last_person",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda coordinator, _camera: coordinator.last_person,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    slugs = list(data.coordinator.data)
    entities: list[SensorEntity] = [
        Ec2Sensor(data, slug, description)
        for slug in slugs
        for description in SENSORS
        # The event list belongs to the gateway, not to one camera; it can be
        # pinned on a camera only when there is just one.
        if description.key not in ("last_motion", "last_person") or len(slugs) == 1
        # A camera can be asked only with the miio token of its gateway.
        if description.key != "answer_time" or (data.alive and data.alive.can_ask)
    ]
    entities += [Ec2StreamStatusSensor(data, slug) for slug in slugs]
    entities.append(Ec2GatewayStatusSensor(data, entry.title))
    entities.append(Ec2SdCardSensor(data, entry.title))
    entities += [
        Ec2CardSensor(data, entry.title, description) for description in CARD_SENSORS
    ]
    entities.append(
        Ec2GatewayKeySensor(data, entry.title, str(entry.data[CONF_GATEWAY_DID]))
    )
    async_add_entities(entities)


def gateway_device_info(data: Ec2RuntimeData, title: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, data.gateway_id)},
        name=f"{title} gateway",
        manufacturer="IMILAB / Xiaomi",
        model="EC2 gateway",
        model_id=GATEWAY_MODEL,
    )


class Ec2StreamStatusSensor(CoordinatorEntity[Ec2Coordinator], SensorEntity):
    """How the last attempt to open the camera ended.

    Unknown until somebody opens it: finding out any other way would wake it.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "stream_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATES
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, data: Ec2RuntimeData, slug: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_stream_status"

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self.coordinator.data.get(self._slug)
        )

    @property
    def native_value(self) -> str | None:
        return self.coordinator.stream_attributes(self._slug)["status"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = self.coordinator.stream_attributes(self._slug)
        del attributes["status"]
        return attributes


class Ec2GatewayStatusSensor(CoordinatorEntity[Ec2Coordinator], SensorEntity):
    """Whether the gateway answers, on the LAN or at least through the cloud."""

    _attr_has_entity_name = True
    _attr_translation_key = "gateway_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = GATEWAY_STATES
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, data: Ec2RuntimeData, title: str) -> None:
        super().__init__(data.coordinator)
        self._attr_unique_id = f"{data.gateway_id}_status"
        self._attr_device_info = gateway_device_info(data, title)

    @property
    def native_value(self) -> str | None:
        return self.coordinator.gateway_state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "diagnosis": self.coordinator.diagnosis,
            "cloud_error": self.coordinator.cloud_error,
            "last_checked": self.coordinator.gateway_checked,
            "offline_since": self.coordinator.journal.offline.get(GATEWAY),
            # When it last started, as its uptime said when that was noticed.
            "started_at": self.coordinator.journal.gateway_boot,
            **self.coordinator.gateway_info,
        }


# What the SD card sensor can say; the last one is for a code nobody has seen.
SD_OPTIONS = [*SD_STATES.values(), "unknown_state"]


def _moment(stamp: int | None) -> datetime | None:
    """A time on the card, which counts in seconds."""
    return datetime.fromtimestamp(stamp, tz=UTC) if stamp else None


class Ec2SdCardSensor(CoordinatorEntity[Ec2Coordinator], SensorEntity):
    """The state of the SD card in the gateway, which records when there is one.

    What else there is to say about the card has sensors of its own, see
    CARD_SENSORS.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "sd_card"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = SD_OPTIONS
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, data: Ec2RuntimeData, title: str) -> None:
        super().__init__(data.coordinator)
        self._data = data
        self._title = title
        self._attr_unique_id = f"{data.gateway_id}_sd_card"

    @property
    def device_info(self) -> DeviceInfo:
        return gateway_device_info(self._data, self._title)

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.settings.sd_card is not None

    @property
    def native_value(self) -> str | None:
        card = self.coordinator.settings.sd_card
        return SD_STATES.get(card[0], "unknown_state") if card else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        card = self.coordinator.settings.sd_card
        return {"total_mb": card[1], "free_mb": card[2]} if card else {}


def _storage(data: Ec2RuntimeData, index: int) -> int | None:
    """The size of the card or what is free on it, in MB, as the gateway says."""
    card = data.coordinator.settings.sd_card
    return card[index] if card else None


def card_content(data: Ec2RuntimeData) -> dict[str, Any] | None:
    """What is on the card, as its list says; None until that has been read.

    Each camera has its own recordings on the one card, so with several of them
    it takes the lists of all.
    """
    contents = [card.content() for card in data.cards.values()]
    if not contents or not all(contents):
        return None
    return {
        "recordings": sum(c["recordings"] for c in contents),
        "oldest": _moment(
            min((c["oldest"] for c in contents if c["oldest"]), default=None)
        ),
        "newest": _moment(
            max((c["newest"] for c in contents if c["newest"]), default=None)
        ),
        "hours": round(sum(c["seconds"] for c in contents) / 3600, 1),
        "listed": min(c["listed"] for c in contents),
    }


@dataclass(frozen=True, kw_only=True)
class Ec2CardDescription(SensorEntityDescription):
    """How to read one thing about the SD card."""

    value: Callable[[Ec2RuntimeData], Any]


# Next to nothing free is normal: the oldest recordings make room. What tells
# more is how many recordings there are and how far back they go, which the list
# of the card says; it is read every few hours, without the camera.
CARD_SENSORS: tuple[Ec2CardDescription, ...] = (
    Ec2CardDescription(
        key="sd_card_size",
        translation_key="sd_card_size",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: _storage(data, 1),
    ),
    Ec2CardDescription(
        key="sd_card_free",
        translation_key="sd_card_free",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        suggested_display_precision=0,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: _storage(data, 2),
    ),
    Ec2CardDescription(
        key="sd_card_recordings",
        translation_key="sd_card_recordings",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: (card_content(data) or {}).get("recordings"),
    ),
    Ec2CardDescription(
        key="sd_card_oldest",
        translation_key="sd_card_oldest",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: (card_content(data) or {}).get("oldest"),
    ),
    Ec2CardDescription(
        key="sd_card_newest",
        translation_key="sd_card_newest",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: (card_content(data) or {}).get("newest"),
    ),
    Ec2CardDescription(
        key="sd_card_recorded",
        translation_key="sd_card_recorded",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: (card_content(data) or {}).get("hours"),
    ),
)


class Ec2CardSensor(CoordinatorEntity[Ec2Coordinator], SensorEntity):
    """One thing about the SD card in the gateway."""

    _attr_has_entity_name = True
    entity_description: Ec2CardDescription

    def __init__(
        self, data: Ec2RuntimeData, title: str, description: Ec2CardDescription
    ) -> None:
        super().__init__(data.coordinator)
        self.entity_description = description
        self._data = data
        self._title = title
        self._attr_unique_id = f"{data.gateway_id}_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        return gateway_device_info(self._data, self._title)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> int | float | datetime | None:
        return self.entity_description.value(self._data)


class Ec2GatewayKeySensor(SensorEntity):
    """Since when the gateway has presented its current P2P key.

    The cloud signs our client key against the gateway's key, and that
    signature keeps opening the camera -- with or without internet -- until
    the gateway rotates the key. So the age of the key is how long the
    cameras would survive an internet outage, and the history of this sensor
    is the record of how often the key changes.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "p2p_key_since"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, data: Ec2RuntimeData, title: str, did: str) -> None:
        self._data = data
        self._did = did
        self._attr_unique_id = f"{data.gateway_id}_p2p_key_since"
        self._attr_device_info = gateway_device_info(data, title)

    async def async_added_to_hass(self) -> None:
        @callback
        def _changed(did: str) -> None:
            if did == self._did:
                self.async_write_ha_state()

        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_P2P, _changed))

    @property
    def _state(self) -> dict[str, Any] | None:
        return self._data.go2rtc.p2p.get(self._did)

    @property
    def available(self) -> bool:
        # Nothing to say until the first connection shows us a key.
        return self._state is not None

    @property
    def native_value(self) -> datetime | None:
        state = self._state
        return state["since"] if state else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self._state or {}
        return {
            "key": state.get("key"),
            "connections_with_this_key": state.get("connections"),
            "connections_without_cloud": state.get("cached_connections"),
            "key_rotations_seen": state.get("rotations"),
            "previous_key_lifetime_min_s": state.get("previous_lifetime_min"),
            "previous_key_lifetime_max_s": state.get("previous_lifetime_max"),
        }


class Ec2Sensor(CoordinatorEntity[Ec2Coordinator], SensorEntity):
    """One reading for one camera."""

    _attr_has_entity_name = True
    entity_description: Ec2SensorDescription

    def __init__(
        self, data: Ec2RuntimeData, slug: str, description: Ec2SensorDescription
    ) -> None:
        super().__init__(data.coordinator)
        self.entity_description = description
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_{description.key}"

    @property
    def _camera(self) -> CameraInfo | None:
        return self.coordinator.data.get(self._slug)

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(self._data, self._slug, self._camera)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> int | float | str | datetime | None:
        return self.entity_description.value(self.coordinator, self._camera)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes is None:
            return None
        return self.entity_description.attributes(self.coordinator, self._camera)
