"""Regression tests for Weishaupt device registry metadata."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call
from zoneinfo import ZoneInfo
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ha_stubs  # noqa: E402  (installs the Home Assistant stand-ins)

sensors = ha_stubs.load("sensors")
sensor = ha_stubs.load("sensor")
switch = ha_stubs.load("switch")
fake_device_registry = ha_stubs.fake_device_registry


class SensorDefinitionTests(unittest.TestCase):
    """Test register metadata used to poll sensor values."""

    def test_previous_day_heat_sensors_use_total_state_class(self) -> None:
        """Previous-day energy values are valid totals for long-term statistics."""
        keys = {
            "wtc_tageswaermemenge_vortag_gesamt",
            "wtc_tageswaermemenge_vortag_heizen",
            "wtc_tageswaermemenge_vortag_ww",
        }

        for definition in sensors.ALL_SENSORS:
            if definition.key in keys:
                self.assertEqual(
                    definition.state_class,
                    sensors.SensorStateClass.TOTAL,
                )
                keys.remove(definition.key)

        self.assertEqual(keys, set())

    def test_hk1_heating_curve_registers(self) -> None:
        """Both HK1 curve settings use hardware-validated registers."""
        expected = {
            "sg_heizkurvensteilheit_hk1": (0x254B, None),
            "sg_heizkurve_parallelverschiebung_hk1": (0x25AD, "K"),
        }

        for key, (object_index, unit) in expected.items():
            matches = [
                definition
                for definition in sensors.SG_SENSORS
                if definition.key == key
            ]
            self.assertEqual(len(matches), 1)
            definition = matches[0]

            self.assertEqual(
                (
                    definition.mi,
                    definition.mx,
                    definition.ox,
                    definition.os,
                    definition.vs,
                ),
                (0x02, 0x00, object_index, 0x02, 2),
            )
            self.assertEqual(
                definition.group,
                sensors.WeishauptDeviceGroup.SG,
            )
            self.assertEqual(definition.scale, 0.1)
            self.assertEqual(definition.unit, unit)
            self.assertTrue(definition.poll)

            for raw, expected_value in (
                (85, 8.5),
                (90, 9.0),
                (80, 8.0),
            ):
                entity = sensor.WeishauptSensorEntity(
                    coordinator=SimpleNamespace(
                        data={key: {"value_int": raw}}
                    ),
                    sensor_def=definition,
                    entry=SimpleNamespace(entry_id="entry-123"),
                )
                self.assertEqual(entity.native_value, expected_value)

        parallel = next(
            definition
            for definition in sensors.SG_SENSORS
            if definition.key == "sg_heizkurve_parallelverschiebung_hk1"
        )
        self.assertTrue(parallel.signed)

        # Software decoding only: negative hardware values are unverified.
        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(
                data={parallel.key: {"value_int": 0xFFFB}}
            ),
            sensor_def=parallel,
            entry=SimpleNamespace(entry_id="entry-123"),
        )
        self.assertEqual(entity.native_value, -0.5)

    def test_hk2_definitions_use_second_module_index(self) -> None:
        """Expose the documented HK2 registers through module index one."""
        self.assertEqual(
            [sensor_def.modbus_reg for sensor_def in sensors.HK_SENSORS],
            [
                "1030",
                "1031",
                "1032",
                "1033",
                "1036",
                "1037",
                "1038",
                "1039",
                "1040",
                "1041",
                "1042",
                "1043",
                "1045",
                "1046",
            ],
        )
        self.assertTrue(
            all(
                sensor_def.mx == 0x01
                and sensor_def.group is sensors.WeishauptDeviceGroup.HK
                for sensor_def in sensors.HK_SENSORS
            )
        )

    def test_hk3_definitions_assume_second_module_address(self) -> None:
        """Assume the second EM-HK module addresses itself as MX=2 (#11)."""
        self.assertEqual(len(sensors.HK3_SENSORS), len(sensors.HK_SENSORS))
        self.assertTrue(
            all(
                sensor_def.mx == 0x02
                and sensor_def.group is sensors.WeishauptDeviceGroup.HK3
                for sensor_def in sensors.HK3_SENSORS
            )
        )

    def test_date_components_use_year_month_day_byte_order(self) -> None:
        """Map the device date bytes to their corresponding components."""
        date_definitions = {
            sensor_def.key: (sensor_def.os, sensor_def.modbus_reg)
            for sensor_def in sensors.SG_SENSORS
            if sensor_def.key.startswith("sg_datum_")
        }

        self.assertEqual(
            date_definitions,
            {
                "sg_datum_jahr": (0x02, "153"),
                "sg_datum_monat": (0x03, "154"),
                "sg_datum_tag": (0x04, "155"),
            },
        )


class HK1AdditionalSensorTests(unittest.TestCase):
    def test_gebaeudebauweise_labels(self) -> None:
        """Building construction class 1-5 maps to its documented label."""
        d = next(d for d in sensors.SG_SENSORS if d.key == "sg_gebaeudebauweise_hk1")
        labels = {1: "sehr leicht", 2: "leicht", 3: "mittel", 4: "schwer", 5: "sehr schwer"}
        for raw, label in labels.items():
            with self.subTest(raw=raw):
                entity = sensor.WeishauptSensorEntity(
                    coordinator=SimpleNamespace(data={d.key: {"value_int": raw, "value_hex": f"{raw:02x}"}}),
                    sensor_def=d,
                    entry=SimpleNamespace(entry_id="test"),
                )
                self.assertEqual(entity.native_value, label)

    def test_hardware_validated_hk1_additional_settings(self) -> None:
        """Validate register metadata and exposed Home Assistant values."""
        expected = {
            "sg_vorlaufsolltemperatur_heizgrenze_hk1": (0x25C7, 2, 8.0, 80),
            "sg_frostschutz_aussentemperatur_hk1": (0x2554, 2, 0.0, 0),
            "sg_aufheizoptimierung_hk1": (0x25A3, 1, "Aus", 0),
            "sg_gebaeudebauweise_hk1": (0x256E, 1, "leicht", 2),
            "sg_vorlaufsolltemperatur_minimal_hk1": (0x251B, 2, 15.0, 150),
            "sg_vorlaufsolltemperatur_maximal_hk1": (0x251C, 2, 80.0, 800),
            "sg_sowi_umschalttemperatur_hk1": (0x257B, 2, 16.0, 160),
            "sg_niveauanhebung_aussentemperatur_hk1": (0x2581, 2, None, 0xFF38),
            "sg_warmwasserprioritaet_hk1": (0x2537, 1, "Vorrang", 0),
            "sg_raumsolltemperatur_heizgrenze_hk1": (0x257C, 1, "Ein", 1),
        }
        for key, (ox, vs, expected_value, raw) in expected.items():
            with self.subTest(key=key):
                matches = [d for d in sensors.SG_SENSORS if d.key == key]
                self.assertEqual(len(matches), 1)
                d = matches[0]
                self.assertEqual((d.mi, d.mx, d.ox, d.os, d.vs),
                                 (2, 0, ox, 2, vs))
                self.assertTrue(d.poll)
                if ox in (0x251B, 0x251C, 0x257B):
                    self.assertEqual(d.request_vs, 1)
                entity = sensor.WeishauptSensorEntity(
                    coordinator=SimpleNamespace(data={key: {
                        "value_int": raw, "value_hex": f"{raw:0{vs*2}x}"}}),
                    sensor_def=d,
                    entry=SimpleNamespace(entry_id="test"),
                )
                self.assertEqual(entity.native_value, expected_value)


class SensorTimestampTests(unittest.TestCase):
    """Test the consolidated device timestamp entity."""

    def test_device_time_uses_configured_timezone(self) -> None:
        """Return an aware datetime in Home Assistant's configured timezone."""
        sensor_def = next(
            sensor_def
            for sensor_def in sensors.SG_SENSORS
            if sensor_def.key == "sg_device_time"
        )
        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(
                data={
                    "sg_uhrzeit_stunden": {"value_int": 13},
                    "sg_uhrzeit_minuten": {"value_int": 49},
                    "sg_datum_jahr": {"value_int": 26},
                    "sg_datum_monat": {"value_int": 8},
                    "sg_datum_tag": {"value_int": 29},
                }
            ),
            sensor_def=sensor_def,
            entry=SimpleNamespace(entry_id="entry-123"),
        )
        entity.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Berlin"))

        self.assertEqual(
            entity.native_value,
            datetime(2026, 8, 29, 13, 49, tzinfo=ZoneInfo("Europe/Berlin")),
        )


class SensorCounterTests(unittest.TestCase):
    """Test the burner counter registers confirmed in JS-DE-Tech/hacs-weishaupt-lan."""

    def _definition(self, key: str):
        return next(d for d in sensors.WTC_SENSORS if d.key == key)

    def test_burner_counter_addresses(self) -> None:
        """Starts and hours use the confirmed 09/01/2920 and 09/01/2921 addresses."""
        starts = self._definition("wtc_brennerstarts_gesamt")
        hours = self._definition("wtc_betriebsstunden_gesamt")
        self.assertEqual(
            (starts.mi, starts.mx, starts.ox, starts.os, starts.vs),
            (0x09, 0x01, 0x2920, 0x00, 2),
        )
        self.assertEqual(
            (hours.mi, hours.mx, hours.ox, hours.os, hours.vs),
            (0x09, 0x01, 0x2921, 0x00, 2),
        )

    def test_maintenance_registers_are_diagnostic_and_disabled(self) -> None:
        """Maintenance hours and interval use 09/01/2641 and 09/01/2642, disabled by default."""
        remaining = self._definition("wtc_zeit_bis_wartung")
        interval = self._definition("wtc_wartungsintervall")
        self.assertEqual(
            (remaining.mi, remaining.mx, remaining.ox, remaining.os, remaining.vs),
            (0x09, 0x01, 0x2641, 0x00, 2),
        )
        self.assertEqual(
            (interval.mi, interval.mx, interval.ox, interval.os, interval.vs),
            (0x09, 0x01, 0x2642, 0x00, 2),
        )
        for definition in (remaining, interval):
            self.assertEqual(definition.entity_category, "diagnostic")
            self.assertFalse(definition.entity_registry_enabled_default)

    def test_burner_counters_decode_unscaled(self) -> None:
        """Raw values pass through unscaled: 31261 starts, 5604 hours."""
        for key, raw in (
            ("wtc_brennerstarts_gesamt", 31261),
            ("wtc_betriebsstunden_gesamt", 5604),
        ):
            entity = sensor.WeishauptSensorEntity(
                coordinator=SimpleNamespace(data={key: {"value_int": raw}}),
                sensor_def=self._definition(key),
                entry=SimpleNamespace(entry_id="entry-123"),
            )
            self.assertEqual(entity.native_value, raw)


class CumulativeEnergyTests(unittest.IsolatedAsyncioTestCase):
    """The running total survives restarts and device outages."""

    SOURCE = "wtc_tageswaermemenge_vortag_gesamt"

    def make(self, raw: int | None):
        definition = next(
            d for d in sensors.WTC_SENSORS if d.key == "wtc_waermemenge_gesamt_kumuliert"
        )
        entity = sensor.WeishauptCumulativeEnergySensor(
            coordinator=SimpleNamespace(
                data={} if raw is None else {self.SOURCE: {"value_int": raw}},
                last_update_success=raw is not None,
            ),
            sensor_def=definition,
            entry=SimpleNamespace(entry_id="entry-123"),
        )
        return entity

    async def test_restores_native_value_not_the_displayed_unit(self) -> None:
        entity = self.make(3850)
        entity.last_state = SimpleNamespace(state="1.2", attributes={"source_value": 3200})  # MWh
        entity.last_sensor_data = SimpleNamespace(native_value=1200.0)

        await entity.async_added_to_hass()

        self.assertEqual(entity.native_value, 1238.5)

    async def test_stays_available_while_the_device_does_not_answer(self) -> None:
        entity = self.make(None)
        entity.last_state = SimpleNamespace(state="12.5", attributes={"source_value": 3200})
        entity.last_sensor_data = SimpleNamespace(native_value=12.5)

        await entity.async_added_to_hass()

        self.assertTrue(entity.available)
        self.assertEqual(entity.native_value, 12.5)
        self.assertEqual(entity.extra_state_attributes["source_value"], 3200)

    def test_source_register_is_polled_for_it(self) -> None:
        """Also when the source sensor itself is disabled."""
        self.assertEqual(self.make(1).coordinator_context, frozenset({self.SOURCE}))


class SensorPrecisionTests(unittest.TestCase):
    """Test rounding of scaled sensor values."""

    def test_wtc_istleistung_rounds_to_whole_percent(self) -> None:
        """Expose the modulation level as whole percent like the display."""
        sensor_def = next(
            sensor_def
            for sensor_def in sensors.WTC_SENSORS
            if sensor_def.key == "wtc_istleistung"
        )
        self.assertEqual(
            (sensor_def.mi, sensor_def.mx, sensor_def.ox, sensor_def.os, sensor_def.vs),
            (0x07, 0x00, 0x2534, 0x00, 2),
        )

        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(
                data={"wtc_istleistung": {"value_int": 6819}}
            ),
            sensor_def=sensor_def,
            entry=SimpleNamespace(entry_id="entry-123"),
        )

        self.assertEqual(entity.native_value, 68)
        self.assertIsInstance(entity.native_value, int)
        self.assertEqual(entity._attr_suggested_display_precision, 0)


class SensorDeviceInfoTests(unittest.TestCase):
    """Test device registry metadata for sensor entities."""

    def test_system_device_has_no_via_device(self) -> None:
        """The SG device is the root of the device tree."""
        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(data={}),
            sensor_def=sensors.SG_SENSORS[0],
            entry=SimpleNamespace(entry_id="entry-123"),
        )

        self.assertEqual(
            entity.device_info["identifiers"],
            {("weishaupt_wtc", "entry-123_sg")},
        )
        self.assertNotIn("via_device", entity.device_info)
        self.assertNotIn("via_device_id", entity.device_info)

    def test_child_device_points_to_system_device(self) -> None:
        """Non-SG groups should reference the SG device's registry id as via_device_id."""
        fake_device_registry.register(
            ("weishaupt_wtc", "entry-123_sg"), "entry-123", "sg-device-id"
        )
        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(data={}),
            sensor_def=sensors.WTC_SENSORS[0],
            entry=SimpleNamespace(entry_id="entry-123"),
        )
        entity.hass = SimpleNamespace()

        self.assertEqual(
            entity.device_info["identifiers"],
            {("weishaupt_wtc", "entry-123_wtc")},
        )
        self.assertEqual(entity.device_info["via_device_id"], "sg-device-id")

    def test_hk2_device_is_named_as_second_heating_circuit(self) -> None:
        """Identify module index one as heating circuit two."""
        entity = sensor.WeishauptSensorEntity(
            coordinator=SimpleNamespace(data={}),
            sensor_def=sensors.HK_SENSORS[0],
            entry=SimpleNamespace(entry_id="entry-123"),
        )
        entity.hass = SimpleNamespace()

        self.assertEqual(entity.device_info["name"], "Weishaupt Heizkreis 2")


class StateIconTests(unittest.TestCase):
    """Icons follow the current value."""

    def icon(self, key: str, data: dict) -> str | None:
        sensor_def = next(d for d in sensors.ALL_SENSORS if d.key == key)
        entity = sensor.WeishauptSensorEntity(
            SimpleNamespace(data=data), sensor_def, SimpleNamespace(entry_id="entry-123")
        )
        return entity.icon

    def test_burner_phase_icon(self) -> None:
        key = "wtc_betriebsphase_brenner"
        self.assertEqual(self.icon(key, {key: {"value_int": 0}}), "mdi:fire-off")
        self.assertEqual(self.icon(key, {key: {"value_int": 3}}), "mdi:fire")
        self.assertEqual(self.icon(key, {}), "mdi:fire")  # not read yet: the static icon

    def test_fault_status_icon_reads_its_segment_of_the_error_block(self) -> None:
        block = {"sg_canopen_fehlerblock": {"value_hex": "0000000100000000"}}
        self.assertEqual(self.icon("sg_fehler_warnung_status", block), "mdi:alert-circle")
        block = {"sg_canopen_fehlerblock": {"value_hex": "0000000000000000"}}
        self.assertEqual(
            self.icon("sg_fehler_warnung_status", block), "mdi:check-circle-outline"
        )

    def test_icons_json_follows_hassfest_rules(self) -> None:
        """State keys are slugs and no state repeats the default icon."""
        import json
        import re

        icons = json.loads((ha_stubs.PACKAGE_ROOT / "icons.json").read_text())
        for platform in icons["entity"].values():
            for key, section in platform.items():
                self.assertRegex(key, r"^[a-z0-9_]+$")
                for state, icon in section.get("state", {}).items():
                    self.assertTrue(re.fullmatch(r"[a-z0-9_-]+", state), state)
                    self.assertNotEqual(icon, section["default"], f"{key}.{state}")


class EnabledDefaultTests(unittest.TestCase):
    """Which sensors a new installation starts with."""

    def enabled_default(self, key: str):
        sensor_def = next(d for d in sensors.ALL_SENSORS if d.key == key)
        entity = sensor.WeishauptSensorEntity(
            SimpleNamespace(data={}), sensor_def, SimpleNamespace(entry_id="entry-123")
        )
        return getattr(entity, "_attr_entity_registry_enabled_default", True)

    def test_cascade_sensors_start_disabled(self) -> None:
        """Only installations with an EM-KA cascade module need them."""
        for key in ("sg_folgewechsel", "sg_kaskade_sollwert_ww"):
            self.assertFalse(self.enabled_default(key), key)

    def test_regular_and_opted_in_diagnostic_sensors_start_enabled(self) -> None:
        self.assertTrue(self.enabled_default("wtc_kesseltemperatur"))
        self.assertTrue(self.enabled_default("sg_fehlernummer"))
        self.assertFalse(self.enabled_default("sg_canopen_fehlerblock"))


class EntityContextTests(unittest.TestCase):
    """Entities tell the coordinator which registers they read."""

    def test_sensor_context_lists_the_registers_it_reads(self) -> None:
        by_key = {d.key: d for d in sensors.ALL_SENSORS}
        coordinator = SimpleNamespace(data={})
        entry = SimpleNamespace(entry_id="entry-123")

        def context(key):
            return sensor.WeishauptSensorEntity(coordinator, by_key[key], entry).coordinator_context

        self.assertEqual(context("wtc_kesseltemperatur"), {"wtc_kesseltemperatur"})
        self.assertEqual(context("sg_device_time"), set(sensors.DEVICE_TIME_KEYS))
        self.assertEqual(context("sg_fehlernummer"), {"sg_canopen_fehlerblock"})


class WarmwasserSwitchTests(unittest.IsolatedAsyncioTestCase):
    """Test the Warmwasser on/off switch (WW0 object 0x2520: 1 Ein, 2 Aus)."""

    def setUp(self) -> None:
        self.coordinator = SimpleNamespace(
            data={},
            client=SimpleNamespace(write_parameter=AsyncMock(return_value=True)),
            async_request_refresh=AsyncMock(),
            invalidate=Mock(),
        )
        sensor_def = next(
            d for d in sensors.SG_SENSORS if d.key == "sg_betriebsart_warmwasser"
        )
        self.entity = switch.WeishauptWarmwasserSwitch(
            coordinator=self.coordinator,
            sensor_def=sensor_def,
            entry=SimpleNamespace(entry_id="entry-123"),
        )

    def test_is_on_maps_ein_aus_and_unknown_values(self) -> None:
        """Read Ein as on, Aus as off, and any other value as unknown."""
        for raw, expected in ((1, True), (2, False), (7, None)):
            self.coordinator.data = {"sg_betriebsart_warmwasser": {"value_int": raw}}
            self.assertIs(self.entity.is_on, expected)

        self.coordinator.data = {}
        self.assertIsNone(self.entity.is_on)

    async def test_turn_on_and_off_write_ein_aus_then_refresh(self) -> None:
        """Write 1 for on and 2 for off to MI 03 / OX 0x2520, then read back."""
        await self.entity.async_turn_on()
        await self.entity.async_turn_off()

        self.coordinator.client.write_parameter.assert_has_awaits(
            [
                call(mi=0x03, mx=0x00, ox=0x2520, os_val=0x02, vs=1, value_int=1),
                call(mi=0x03, mx=0x00, ox=0x2520, os_val=0x02, vs=1, value_int=2),
            ]
        )
        self.assertEqual(self.coordinator.async_request_refresh.await_count, 2)
        # The written register is read back right away, not when its class is due.
        self.coordinator.invalidate.assert_called_with({"sg_betriebsart_warmwasser"})

    async def test_failed_write_is_logged_not_raised(self) -> None:
        """A failing client must not raise into HA; state is still refreshed."""
        self.coordinator.client.write_parameter.side_effect = RuntimeError("offline")

        with self.assertLogs("custom_components.weishaupt_wtc.switch", level="ERROR"):
            await self.entity.async_turn_off()

        self.coordinator.async_request_refresh.assert_awaited_once()

    async def test_blocked_write_is_shown_to_the_user(self) -> None:
        """Paused or throttled: nothing was sent, so say so instead of reading back."""
        self.coordinator.client.write_parameter.side_effect = (
            switch.WeishauptRequestBlockedError("Wait 42 s")
        )

        with self.assertRaises(switch.HomeAssistantError):
            await self.entity.async_turn_off()

        self.coordinator.async_request_refresh.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
