"""Exercise import planning and routing without connecting to meters."""

from dataclasses import replace
import unittest

from custom_components.sw_satec_modbus.config_model import (
    EXPORT_ENERGY_ENABLED,
    EXPORT_ENERGY_METERS,
    ConfigurationError,
    SkippedRow,
    export_energy_enabled,
    export_energy_options,
    fast_poll_settings,
    gateway_data,
    plan_import,
    polling_options,
    serial_matches,
    stored_export_energy_options,
    stored_polling_options,
    visible_import_issues,
)
from custom_components.sw_satec_modbus.workbook import MeterRow

_METER = MeterRow(
    name="Example meter",
    model="BFM-II",
    endpoint="192.0.2.1",
    route="COM 4",
    unit_id=21,
    channel=1,
    phase_count=3,
    serial="000021",
    kind="electricity",
    source_sheet="Meters",
    source_row=7,
    notes=None,
)


class ConfigModelTests(unittest.TestCase):
    def test_returned_energy_defaults_to_all_meters(self):
        self.assertTrue(export_energy_enabled({}, "existing-meter"))
        self.assertTrue(
            export_energy_enabled(
                {EXPORT_ENERGY_ENABLED: True, EXPORT_ENERGY_METERS: ["other-meter"]},
                "new-meter",
            )
        )

    def test_returned_energy_off_enables_only_selected_meters(self):
        options = export_energy_options(
            {EXPORT_ENERGY_ENABLED: False, EXPORT_ENERGY_METERS: ["meter-b", "meter-b"]},
            {"meter-a", "meter-b"},
        )
        self.assertEqual(options[EXPORT_ENERGY_METERS], ["meter-b"])
        self.assertTrue(export_energy_enabled(options, "meter-b"))
        self.assertFalse(export_energy_enabled(options, "meter-a"))
        self.assertFalse(export_energy_enabled(options, "new-meter"))

    def test_returned_energy_can_be_disabled_without_meters(self):
        options = export_energy_options({EXPORT_ENERGY_ENABLED: False}, set())
        self.assertEqual(options[EXPORT_ENERGY_METERS], [])
        self.assertFalse(export_energy_enabled(options, "new-meter"))

    def test_returned_energy_rejects_obsolete_or_malformed_selection(self):
        for selection in (["removed-meter"], "meter-a", [None]):
            with self.subTest(selection=selection):
                with self.assertRaises(ConfigurationError) as raised:
                    export_energy_options({EXPORT_ENERGY_METERS: selection}, {"meter-a"})
                self.assertEqual(raised.exception.field, EXPORT_ENERGY_METERS)
                self.assertEqual(raised.exception.code, "meter_selection_changed")

    def test_returned_energy_form_filters_stored_exceptions(self):
        options = {
            EXPORT_ENERGY_ENABLED: False,
            EXPORT_ENERGY_METERS: ["removed-meter", "meter-a", "meter-a", None],
        }
        self.assertEqual(
            stored_export_energy_options(options, {"meter-a"}),
            {EXPORT_ENERGY_ENABLED: False, EXPORT_ENERGY_METERS: ["meter-a"]},
        )

    def test_other_route_cannot_hide_duplicate_behind_unsupported_model(self):
        other_route = replace(_METER, model="Unknown model", route="COM 5", source_row=9)

        candidates, skipped = plan_import((_METER, other_route), "192.0.2.1", set())

        self.assertEqual(candidates, {})
        self.assertEqual([item.row for item in skipped], [7, 9])
        self.assertTrue(all("duplicate_unit_id" in item.reasons for item in skipped))
        self.assertEqual(skipped[0].name, _METER.name)
        self.assertEqual(skipped[0].unit_id, _METER.unit_id)

    def test_named_exclusions_remain_visible_after_twenty_diagnostics(self):
        anonymous = [SkippedRow("Meters", row, ("missing_name",)) for row in range(1, 26)]
        named = SkippedRow("Meters", 26, ("unsupported_profile",), "Other model", "Shop", 73)

        shown = visible_import_issues([*anonymous, named])

        self.assertEqual(shown[0], named)
        self.assertEqual(shown[1:], anonymous[:20])

    def test_main_feeds_with_supported_models_are_eligible(self):
        em133 = replace(_METER, model="EM133", unit_id=4)
        pm175 = replace(_METER, model="PM175", unit_id=2)
        pm174 = replace(_METER, model="PM174", unit_id=11)
        pm335 = replace(_METER, model="PM335-5", unit_id=3)
        pm335_pro = replace(_METER, model="PM335", unit_id=12)
        unsupported_variant = replace(_METER, model="PM335-T", unit_id=13)

        candidates, skipped = plan_import(
            (em133, pm175, pm174, pm335, pm335_pro, unsupported_variant),
            "192.0.2.1",
            set(),
        )

        self.assertEqual([issue.unit_id for issue in skipped], [13])
        self.assertEqual(candidates["2"].data["profile"], "pm175")
        self.assertEqual(candidates["4"].data["profile"], "em133")
        self.assertEqual(candidates["3"].data["profile"], "pm335")
        self.assertNotIn("integer_format_confirmed", candidates["3"].data)
        self.assertEqual(candidates["12"].data["profile"], "pm335_pro")
        self.assertNotIn("integer_format_confirmed", candidates["12"].data)
        self.assertEqual(candidates["11"].data["profile"], "pm174")

    def test_repeat_import_keeps_existing_units_and_other_endpoints_out(self):
        new_meter = replace(_METER, model="PM135EH-5", unit_id=22, source_row=8)
        offsite_meter = replace(new_meter, endpoint="192.0.2.2")

        candidates, skipped = plan_import(
            (_METER, new_meter, offsite_meter), "192.0.2.1", {21}
        )

        self.assertEqual(list(candidates), ["22"])
        self.assertEqual(candidates["22"].data["profile"], "pm135")
        self.assertEqual(candidates["22"].data["physical_serial"], "000021")
        self.assertEqual(skipped[0].reasons, ("existing_unit",))

    def test_serial_comparison_accepts_inventory_padding(self):
        self.assertTrue(serial_matches("000021", 21))
        self.assertFalse(serial_matches("000020", 21))

    def test_gateway_validation_preserves_integer_port(self):
        title, data = gateway_data(
            {"name": " Gateway ", "host": "Meters.Example.", "port": 502.0}
        )
        self.assertEqual(title, "Gateway")
        self.assertEqual(data, {"host": "meters.example", "port": 502})
        with self.assertRaises(ConfigurationError):
            gateway_data({"name": title, "host": data["host"], "port": 502.5})

    def test_legacy_polling_options_use_safe_defaults(self):
        self.assertEqual(
            stored_polling_options({"scan_interval": 45}),
            {"power_scan_interval": 300, "detail_scan_interval": 300},
        )
        self.assertEqual(
            stored_polling_options({"scan_interval": 900, "detail_scan_interval": 600.0}),
            {"power_scan_interval": 300, "detail_scan_interval": 600},
        )
        self.assertEqual(
            stored_polling_options({"power_scan_interval": 30, "detail_scan_interval": 120}),
            {"power_scan_interval": 30, "detail_scan_interval": 300},
        )

    def test_short_normal_interval_is_available_for_total_active_power(self):
        self.assertEqual(
            polling_options({"power_scan_interval": 5.0, "detail_scan_interval": 300}),
            {"power_scan_interval": 5, "detail_scan_interval": 300},
        )
        with self.assertRaises(ConfigurationError) as detail_error:
            polling_options({"power_scan_interval": 5, "detail_scan_interval": 299})
        self.assertEqual(detail_error.exception.field, "detail_scan_interval")
        with self.assertRaises(ConfigurationError) as power_error:
            polling_options({"power_scan_interval": 4, "detail_scan_interval": 300})
        self.assertEqual(power_error.exception.field, "power_scan_interval")
        self.assertEqual(
            stored_polling_options({"power_scan_interval": True, "detail_scan_interval": 301}),
            {"power_scan_interval": 300, "detail_scan_interval": 301},
        )

    def test_fast_poll_settings_convert_minutes_to_seconds(self):
        self.assertEqual(
            fast_poll_settings({"interval_seconds": 1.0, "duration_minutes": 5.0}),
            (1, 300),
        )
        with self.assertRaises(ConfigurationError) as raised:
            fast_poll_settings({"interval_seconds": 1, "duration_minutes": 0})
        self.assertEqual(raised.exception.field, "duration_minutes")
