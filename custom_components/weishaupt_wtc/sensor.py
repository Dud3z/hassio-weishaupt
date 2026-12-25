"""Sensor platform for Weishaupt WTC integration."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import logging
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MAINTENANCE_INTERVAL, DOMAIN
from .coordinator import WeishauptDataUpdateCoordinator
from .health import next_maintenance
from .parsing import (
    accumulate_daily_total,
    build_device_time,
    decode_fault_status,
    decode_fault_status_attributes,
    decode_module_attributes,
    extract_value_segment,
)
from .sensors import (
    ALL_SENSORS,
    DEVICE_TIME_KEYS,
    OPTIONAL_GROUPS,
    WeishauptDeviceGroup,
    WeishauptSensorDefinition,
    polled_keys_for,
)

_LOGGER = logging.getLogger(__name__)

# Values come from the coordinator; nothing to limit.
PARALLEL_UPDATES = 0

FAULT_STATUS_ICONS = {
    "Keine Meldung": "mdi:check-circle-outline",
    "Info": "mdi:information-outline",
    "Warnung": "mdi:alert-outline",
    "Fehler": "mdi:alert-circle",
    "Fehler aktiv": "mdi:alert-circle",
}

DEVICE_GROUP_NAMES = {
    WeishauptDeviceGroup.SG: "Systemgerät",
    WeishauptDeviceGroup.WTC: "WTC Kessel",
    WeishauptDeviceGroup.HK: "Heizkreis 2",
    WeishauptDeviceGroup.HK3: "Heizkreis 3",
    WeishauptDeviceGroup.WW: "Warmwasser",
    WeishauptDeviceGroup.SOL: "Solar",
    WeishauptDeviceGroup.KA: "Kaskade",
    WeishauptDeviceGroup.RF: "Raumfühler",
}

DEVICE_GROUP_MODELS = {
    WeishauptDeviceGroup.SG: "WEM-Systemgerät",
    WeishauptDeviceGroup.WTC: "WTC Brennwertgerät",
    WeishauptDeviceGroup.HK: "EM-HK Heizkreis",
    WeishauptDeviceGroup.HK3: "EM-HK Heizkreis",
    WeishauptDeviceGroup.WW: "EM-WW Warmwasser",
    WeishauptDeviceGroup.SOL: "EM-Sol Solar",
    WeishauptDeviceGroup.KA: "EM-KA Kaskade",
    WeishauptDeviceGroup.RF: "RF Raumfühler",
}


def _device_identifier(entry_id: str, group: WeishauptDeviceGroup) -> tuple[str, str]:
    """Return the device registry identifier for a Weishaupt group."""
    return (DOMAIN, f"{entry_id}_{group.value}")


def _system_device_identifier(entry_id: str) -> tuple[str, str]:
    """Return the device registry identifier for the system device."""
    return _device_identifier(entry_id, WeishauptDeviceGroup.SG)


def _via_device_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Resolve the SG device's registry id for use as via_device_id."""
    registry = dr.async_get(hass)
    sg_device = registry.async_get_device_by_identifier(
        _system_device_identifier(entry_id), entry_id
    )
    return sg_device.id if sg_device is not None else None


def _is_group_active(
    coordinator: WeishauptDataUpdateCoordinator, group: WeishauptDeviceGroup
) -> bool:
    """Return whether an optional device group was detected on this device."""
    if group not in OPTIONAL_GROUPS:
        return True
    return coordinator.active_groups is not None and group in coordinator.active_groups


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Weishaupt WTC sensors from a config entry."""
    coordinator = entry.runtime_data

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_system_device_identifier(entry.entry_id)},
        name="Weishaupt Systemgerät",
        manufacturer="Weishaupt",
        model=DEVICE_GROUP_MODELS[WeishauptDeviceGroup.SG],
    )

    entities: list[SensorEntity] = [
        WeishauptConnectionSensor(coordinator, entry),
        WeishauptRequestRateSensor(coordinator, entry),
    ]
    if entry.options.get(CONF_MAINTENANCE_INTERVAL):
        entities.append(WeishauptNextMaintenanceSensor(coordinator, entry))
    for sensor_def in ALL_SENSORS:
        # Skip creating a read-only sensor when a writable Select, Button or Switch exists
        if sensor_def.key in {"sg_betriebsart_hk1_vorgabe", "sg_warmwasser_push", "sg_betriebsart_warmwasser"}:
            continue
        if not _is_group_active(coordinator, sensor_def.group):
            continue

        entity_class = (
            WeishauptCumulativeEnergySensor
            if sensor_def.accumulate_from is not None
            else WeishauptSensorEntity
        )
        entities.append(
            entity_class(
                coordinator=coordinator,
                sensor_def=sensor_def,
                entry=entry,
            )
        )

    async_add_entities(entities)


class WeishauptSensorEntity(
    CoordinatorEntity[WeishauptDataUpdateCoordinator], SensorEntity
):
    """Representation of a Weishaupt WTC sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WeishauptDataUpdateCoordinator,
        sensor_def: WeishauptSensorDefinition,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        # The context tells the coordinator which registers this entity reads.
        super().__init__(coordinator, context=polled_keys_for(sensor_def))
        self._sensor_def = sensor_def
        self._entry = entry

        # Entity attributes
        self._attr_unique_id = f"{entry.entry_id}_{sensor_def.key}"
        self._attr_translation_key = sensor_def.key
        self._attr_native_unit_of_measurement = sensor_def.unit
        self._attr_device_class = sensor_def.device_class
        self._attr_state_class = sensor_def.state_class
        if sensor_def.precision is not None:
            self._attr_suggested_display_precision = sensor_def.precision

        if sensor_def.entity_category == "diagnostic":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            # Diagnostic sensors start disabled unless their definition says otherwise
            self._attr_entity_registry_enabled_default = False
        elif sensor_def.entity_category == "config":
            self._attr_entity_category = EntityCategory.CONFIG
        if sensor_def.entity_registry_enabled_default is not None:
            self._attr_entity_registry_enabled_default = sensor_def.entity_registry_enabled_default

    @cached_property
    def device_info(self) -> DeviceInfo:
        """Return device info for this sensor."""
        group = self._sensor_def.group
        if group is WeishauptDeviceGroup.SG:
            return DeviceInfo(
                identifiers={_device_identifier(self._entry.entry_id, group)},
                name=f"Weishaupt {DEVICE_GROUP_NAMES.get(group, group.value)}",
                manufacturer="Weishaupt",
                model=DEVICE_GROUP_MODELS.get(group, "Unknown"),
            )
        return DeviceInfo(
            identifiers={_device_identifier(self._entry.entry_id, group)},
            name=f"Weishaupt {DEVICE_GROUP_NAMES.get(group, group.value)}",
            manufacturer="Weishaupt",
            model=DEVICE_GROUP_MODELS.get(group, "Unknown"),
            via_device_id=_via_device_id(self.hass, self._entry.entry_id),
        )

    @property
    def available(self) -> bool:  # type: ignore[override]
        """Return True if the sensor data is available."""
        if self._sensor_def.key == "sg_device_time":
            return (
                super().available
                and self.coordinator.data is not None
                and all(key in self.coordinator.data for key in DEVICE_TIME_KEYS)
            )

        data_key = self._sensor_def.source_key or self._sensor_def.key
        return (
            super().available
            and self.coordinator.data is not None
            and data_key in self.coordinator.data
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()

    def _raw_int(self) -> int | None:
        """Return the register's raw integer, or None while it has not been read."""
        sensor_def = self._sensor_def
        data = (self.coordinator.data or {}).get(sensor_def.source_key or sensor_def.key)
        if data is None:
            return None
        if sensor_def.source_key is None:
            return data["value_int"]
        extracted = extract_value_segment(
            data.get("value_hex", ""),
            sensor_def.byte_offset,
            sensor_def.byte_length or sensor_def.vs,
        )
        return None if extracted is None else extracted[1]

    @property
    def icon(self) -> str | None:
        """Return an icon matching the current value where one is defined."""
        sensor_def = self._sensor_def
        if sensor_def.state_icons is None and sensor_def.key != "sg_fehler_warnung_status":
            return sensor_def.icon
        raw_value = self._raw_int()
        if raw_value is None:
            return sensor_def.icon
        if sensor_def.key == "sg_fehler_warnung_status":
            return FAULT_STATUS_ICONS.get(decode_fault_status(raw_value), sensor_def.icon)
        return sensor_def.state_icons.get(raw_value, sensor_def.icon)

    @property
    def native_value(self) -> Any:  # type: ignore[override]
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None

        sensor_def = self._sensor_def

        # Special handling for the consolidated device time sensor
        if sensor_def.key == "sg_device_time":
            vals: dict[str, int] = {}
            for k in DEVICE_TIME_KEYS:
                d = self.coordinator.data.get(k)
                if not d:
                    return None
                vals[k] = d.get("value_int", 0)

            return build_device_time(vals, ZoneInfo(self.hass.config.time_zone))

        data_key = sensor_def.source_key or sensor_def.key
        data = self.coordinator.data.get(data_key)
        if data is None:
            return None

        raw_value = data["value_int"]
        value_size = sensor_def.byte_length or sensor_def.vs

        if sensor_def.source_key is not None:
            extracted = extract_value_segment(
                data.get("value_hex", ""),
                sensor_def.byte_offset,
                value_size,
            )
            if extracted is None:
                return None
            _, raw_value = extracted

        # Signed values: convert first, so a valid -1 (0xFFFF) is not mistaken
        # for a sentinel. The most negative value (0x8000 / 0x80000000) means
        # 'not available'.
        if sensor_def.signed and value_size in (2, 4):
            bits = 8 * value_size
            if raw_value >= 1 << (bits - 1):
                raw_value -= 1 << bits
            if raw_value == -(1 << (bits - 1)):
                return None
        # Unsigned sentinels: 16-bit 0xFFFF, 32-bit 0xFFFFFFFF
        elif (value_size == 2 and raw_value in (0x8000, 0xFFFF)) or (
            value_size == 4 and raw_value in (0x80000000, 0xFFFFFFFF)
        ):
            return None

        if raw_value in sensor_def.none_values:
            return None

        if sensor_def.key == "sg_fehler_warnung_status":
            return decode_fault_status(raw_value)

        # If there's a value map, return the mapped string
        if sensor_def.value_map is not None:
            return sensor_def.value_map.get(raw_value, f"Unknown ({raw_value})")

        # Apply scale factor
        if sensor_def.scale != 1.0:
            if sensor_def.precision == 0:
                return round(raw_value * sensor_def.scale)
            precision = 2 if sensor_def.precision is None else sensor_def.precision
            return round(raw_value * sensor_def.scale, precision)

        return raw_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:  # type: ignore[override]
        """Return additional state attributes."""
        attrs: dict[str, Any] = {
            "modbus_register": self._sensor_def.modbus_reg,
            "device_group": self._sensor_def.group.value,
        }

        if self._sensor_def.source_key is not None:
            attrs["source_sensor"] = self._sensor_def.source_key

        if self.coordinator.data:
            data_key = self._sensor_def.source_key or self._sensor_def.key
            data = self.coordinator.data.get(data_key)
            if data:
                raw_value_hex = data.get("value_hex", "")
                raw_value_int = data.get("value_int", 0)

                if self._sensor_def.source_key is not None:
                    extracted = extract_value_segment(
                        raw_value_hex,
                        self._sensor_def.byte_offset,
                        self._sensor_def.byte_length or self._sensor_def.vs,
                    )
                    if extracted is not None:
                        raw_value_hex, raw_value_int = extracted

                attrs["raw_value_hex"] = raw_value_hex
                attrs["raw_value_int"] = raw_value_int

                if self._sensor_def.key == "sg_fehler_warnung_status":
                    attrs.update(decode_fault_status_attributes(raw_value_int))
                elif self._sensor_def.key == "sg_fehler_modul":
                    attrs.update(decode_module_attributes(raw_value_int))
                elif self._sensor_def.key == "sg_canopen_fehlerblock":
                    status = extract_value_segment(raw_value_hex, 2, 2)
                    number = extract_value_segment(raw_value_hex, 4, 2)
                    module = extract_value_segment(raw_value_hex, 6, 2)
                    if status is not None:
                        attrs["fault_status"] = decode_fault_status(status[1])
                        attrs.update(decode_fault_status_attributes(status[1]))
                    if number is not None:
                        attrs["fault_number"] = number[1]
                    if module is not None:
                        attrs.update(decode_module_attributes(module[1]))

        return attrs


class WeishauptConnectionSensor(
    CoordinatorEntity[WeishauptDataUpdateCoordinator], SensorEntity
):
    """Whether the device answers, and until when requests are paused if not."""

    _attr_has_entity_name = True
    _attr_translation_key = "verbindung"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ok", "paused", "suspended", "error"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: WeishauptDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the connection status sensor."""
        super().__init__(coordinator, context=frozenset())  # reads no register
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_verbindung"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the Systemgerät."""
        return DeviceInfo(identifiers={_system_device_identifier(self._entry.entry_id)})

    @property
    def available(self) -> bool:
        """Stay available: this sensor reports the failures that make others unavailable."""
        return True

    @property
    def native_value(self) -> str:
        """Return ok, paused (backoff after a failed reply), suspended (switch) or error."""
        if self.coordinator.client.suspended:
            return "suspended"
        if self.coordinator.last_update_success:
            return "ok"
        if self.coordinator.client.pause_remaining > 0:
            return "paused"
        return "error"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when the pause ends and the last error."""
        remaining = self.coordinator.client.pause_remaining
        error = self.coordinator.last_exception
        return {
            "paused_until": (
                (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat(timespec="seconds")
                if remaining > 0
                else None
            ),
            "last_error": None if self.coordinator.last_update_success or error is None else str(error),
        }


class WeishauptNextMaintenanceSensor(
    CoordinatorEntity[WeishauptDataUpdateCoordinator], SensorEntity
):
    """Date the next maintenance is due, from the interval set under Configure."""

    _attr_has_entity_name = True
    _attr_translation_key = "naechste_wartung"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(
        self, coordinator: WeishauptDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the maintenance date sensor."""
        super().__init__(coordinator, context=frozenset())  # reads no register
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_naechste_wartung"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the Systemgerät."""
        return DeviceInfo(identifiers={_system_device_identifier(self._entry.entry_id)})

    @property
    def available(self) -> bool:
        """Independent of the device: the date comes from the options."""
        return True

    @property
    def native_value(self) -> date | None:
        """Return the due date; unknown until a last maintenance date is set."""
        return next_maintenance(self._entry.options)


class WeishauptRequestRateSensor(
    CoordinatorEntity[WeishauptDataUpdateCoordinator], SensorEntity
):
    """Requests sent to the device in the last hour, to see the load the WEM gets."""

    _attr_has_entity_name = True
    _attr_translation_key = "anfragen_pro_stunde"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: WeishauptDataUpdateCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the request rate sensor."""
        super().__init__(coordinator, context=frozenset())  # reads no register
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_anfragen_pro_stunde"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the Systemgerät."""
        return DeviceInfo(identifiers={_system_device_identifier(self._entry.entry_id)})

    @property
    def available(self) -> bool:
        """Also counts while the device fails: the count explains the failure."""
        return True

    @property
    def native_value(self) -> int:
        """Return the number of requests sent in the last hour."""
        return self.coordinator.client.requests_last_hour


class WeishauptCumulativeEnergySensor(WeishauptSensorEntity, RestoreSensor):
    """Running energy total from a daily-value source sensor.

    Only the source sensor is used. Its value changes once a day, and each change adds
    the new value to the total. The total and the last source value are restored after
    a restart, so a restart does not count the same day twice. Days when Home Assistant
    was off are lost, because the device only reports yesterday.
    """

    def __init__(
        self,
        coordinator: WeishauptDataUpdateCoordinator,
        sensor_def: WeishauptSensorDefinition,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the cumulative sensor."""
        super().__init__(coordinator=coordinator, sensor_def=sensor_def, entry=entry)
        self._total = 0.0
        self._last_source: int | None = None

    def _read_source(self) -> int | None:
        """Return the raw source value, or None if it is missing or a sentinel."""
        data = self.coordinator.data
        if not data:
            return None
        item = data.get(self._sensor_def.accumulate_from or "")
        if not item:
            return None
        raw = item.get("value_int")
        if raw is None or raw in (0x80000000, 0xFFFFFFFF):
            return None
        return raw

    def _accumulate(self) -> None:
        """Add the source value to the total when it has changed."""
        raw = self._read_source()
        if raw is None:
            return
        self._total, self._last_source = accumulate_daily_total(
            self._total, self._last_source, raw, self._sensor_def.scale
        )

    async def async_added_to_hass(self) -> None:
        """Restore the total and the last source value, then catch up."""
        await super().async_added_to_hass()
        # The native value, since the state may be in a unit the user chose (e.g. MWh).
        stored = await self.async_get_last_sensor_data()
        if stored is not None and stored.native_value is not None:
            self._total = float(stored.native_value)
        last = await self.async_get_last_state()
        if last is not None:
            source = last.attributes.get("source_value")
            if isinstance(source, int):
                self._last_source = source
        self._accumulate()

    @property
    def available(self) -> bool:  # type: ignore[override]
        """Stay available: the total holds while the device does not answer.

        An unavailable state has no attributes, so a restart during a pause
        would lose source_value.
        """
        return True

    @property
    def native_value(self) -> float:  # type: ignore[override]
        """Return the running total in kWh."""
        return round(self._total, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:  # type: ignore[override]
        """Return the source value used for the next comparison."""
        attrs: dict[str, Any] = {"source_sensor": self._sensor_def.accumulate_from}
        attrs["source_value"] = self._last_source
        return attrs

    @callback
    def _handle_coordinator_update(self) -> None:
        """Accumulate the new source value and write the state."""
        self._accumulate()
        self.async_write_ha_state()
