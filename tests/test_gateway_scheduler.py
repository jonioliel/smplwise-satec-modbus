"""Deterministic gateway scheduler tests without a Home Assistant installation."""

from importlib import import_module
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from math import inf
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


def _load_coordinator():
    package = "custom_components.sw_satec_modbus"
    if find_spec("homeassistant"):
        return import_module(f"{package}.coordinator")

    class Coordinator:
        def __class_getitem__(cls, _item):
            return cls

    class ModbusError(Exception):
        pass

    members = {
        "homeassistant": {},
        "homeassistant.components": {},
        "homeassistant.components.modbus": {
            "async_get_temporary_unit": Mock(),
            "async_get_unit": Mock(),
        },
        "homeassistant.config_entries": {"ConfigEntry": object, "ConfigSubentry": object},
        "homeassistant.core": {"HomeAssistant": object, "callback": lambda fn: fn},
        "homeassistant.helpers": {},
        "homeassistant.helpers.device_registry": {},
        "homeassistant.helpers.update_coordinator": {"DataUpdateCoordinator": Coordinator},
        "modbus_connection": {
            "GatewayPathUnavailableError": type("GatewayPathUnavailableError", (ModbusError,), {}),
            "GatewayTargetError": type("GatewayTargetError", (ModbusError,), {}),
            "ModbusConnectionError": type("ModbusConnectionError", (ModbusError,), {}),
            "ModbusError": ModbusError,
            "ModbusTcpParams": object,
            "ModbusUnit": object,
        },
    }
    modules = {name: ModuleType(name) for name in members}
    for name, attrs in members.items():
        vars(modules[name]).update(attrs)

    path = Path(__file__).parents[1] / "custom_components/sw_satec_modbus/coordinator.py"
    spec = spec_from_file_location(f"{package}._test_coordinator", path)
    coordinator = module_from_spec(spec)
    modules[spec.name] = coordinator
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(coordinator)
    return coordinator


coordinator = _load_coordinator()


class _StopPolling(Exception):
    pass


class _Meter:
    def __init__(self, gateway, unit_id):
        self.gateway = gateway
        self.subentry = SimpleNamespace(subentry_id=str(unit_id), data={"unit_id": unit_id})
        self.priority = coordinator._PollSlot(gateway.runtime.interval, 0)
        self.detail = coordinator._PollSlot(300, inf)
        self.detail_enabled = True
        self.fast_poll = None
        self.attempts = []

    def async_set_fast_poll(self, fast):
        self.fast_poll = fast

    async def async_poll(self, group):
        gateway = self.gateway
        if len(gateway.polls) >= gateway.limit:
            raise _StopPolling
        gateway.polls.append((self.subentry.data["unit_id"], group, gateway.now))
        duration, outcome = self.attempts.pop(0) if self.attempts else (0.7, "ok")
        gateway.now += duration
        slot = self.priority if group == "priority" else self.detail
        slot.finish(gateway.now, "communication_error" if outcome == "timeout" else None)
        return outcome


class _Gateway:
    def __init__(self, interval=300, count=1):
        self.now = 0.0
        self.polls = []
        self.limit = 0
        runtime = self.runtime = coordinator.GatewayRuntime.__new__(coordinator.GatewayRuntime)
        runtime.hass = SimpleNamespace(loop=SimpleNamespace(time=lambda: self.now))
        runtime.entry = SimpleNamespace(pref_disable_polling=False)
        runtime._wake = Mock()
        runtime._metrics = coordinator.GatewayPollMetrics(self.now)
        runtime._next_paced_poll_at = -inf
        runtime._pilot_override = None
        runtime.interval = interval
        runtime.detail_interval = 300
        runtime.meters = [_Meter(self, unit) for unit in range(1, count + 1)]
        runtime._meters_by_id = {meter.subentry.subentry_id: meter for meter in runtime.meters}
        runtime._async_wait = self._advance_clock

    async def _advance_clock(self, next_at):
        if not self.now < next_at < inf:
            raise AssertionError(f"polling stopped or spun at {self.now}, deadline {next_at}")
        self.now = next_at

    async def run(self, count):
        self.limit = count
        try:
            await self.runtime._async_poll()
        except _StopPolling:
            pass


class GatewaySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_interval_paces_reads_and_makes_time_for_due_detail(self):
        gateway = _Gateway(interval=10, count=6)
        gateway.runtime.meters[0].detail.first_at = 0

        await gateway.run(6)

        self.assertEqual(
            [(unit, group) for unit, group, _ in gateway.polls],
            [
                (1, "priority"),
                (2, "priority"),
                (3, "priority"),
                (4, "priority"),
                (1, "detail"),
                (5, "priority"),
            ],
        )
        for (_, _, actual), expected in zip(gateway.polls, range(6), strict=True):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(gateway.runtime.poll_diagnostics()["groups"]["detail"]["poll_count"], 1)

    async def test_slow_default_does_not_pace_due_reads(self):
        gateway = _Gateway(count=2)

        await gateway.run(2)

        self.assertEqual(gateway.polls, [(1, "priority", 0.0), (2, "priority", 0.7)])
        self.assertFalse(gateway.runtime.poll_diagnostics()["fast_pacing_active"])

    async def test_overdue_intervals_are_coalesced_and_retry_backoff_still_applies(self):
        gateway = _Gateway(interval=10)
        gateway.runtime.meters[0].attempts = [(25, "timeout"), (0.7, "skipped")]

        await gateway.run(3)

        self.assertEqual(
            gateway.polls, [(1, "priority", 0.0), (1, "priority", 40.0), (1, "priority", 50.7)]
        )
        snapshot = gateway.runtime.poll_diagnostics()
        self.assertEqual(snapshot["outcomes"]["timeout"], 1)
        self.assertEqual(snapshot["outcomes"]["skipped"], 1)
        self.assertEqual(snapshot["power_cadence"]["sample_count"], 0)

    async def test_override_expiry_wakes_gateway_during_pacing(self):
        gateway = _Gateway(count=2)
        gateway.runtime.meters[0].attempts = [(0.9, "ok")]
        gateway.runtime.start_fast_poll(["1"], 10, 1)

        await gateway.run(2)

        self.assertEqual(gateway.polls, [(1, "priority", 0.0), (2, "priority", 1.0)])
        self.assertFalse(gateway.runtime.poll_diagnostics()["fast_pacing_active"])
        self.assertIsNone(gateway.runtime.meters[0].fast_poll)

    def test_pilot_limit_conflicts_and_restoration(self):
        gateway = _Gateway(count=21)
        runtime = gateway.runtime
        selected = [str(unit) for unit in range(1, 21)]
        with self.assertRaisesRegex(coordinator.PowerPilotError, "pilot_meter_limit"):
            runtime.start_power_pilot([*selected, "21"])
        with self.assertRaisesRegex(coordinator.PowerPilotError, "meter_selection_changed"):
            runtime.start_power_pilot(["missing"])
        runtime.start_fast_poll(["21"], 5, 60)
        with self.assertRaisesRegex(coordinator.PowerPilotError, "fast_poll_already_active"):
            runtime.start_power_pilot(selected)
        runtime.stop_fast_poll(["21"])

        runtime.start_power_pilot(selected)

        data = runtime.poll_diagnostics()
        self.assertEqual(data["power_target_counts"], {"10": 20, "300": 1})
        self.assertEqual(data["fast_target_counts"], {"10": 20})
        self.assertEqual(data["power_pilot"]["duration_seconds"], 1200)
        self.assertEqual(data["power_pilot"]["meter_count"], 20)
        self.assertTrue(data["power_pilot"]["active"])
        self.assertTrue(data["fast_pacing_active"])
        with self.assertRaisesRegex(coordinator.PowerPilotError, "pilot_already_active"):
            runtime.start_fast_poll(["21"], 2, 60)
        with self.assertRaisesRegex(coordinator.PowerPilotError, "pilot_already_active"):
            runtime.start_power_pilot(["21"])
        runtime.stop_fast_poll(["1"])
        self.assertEqual(runtime.poll_diagnostics()["power_pilot"]["meter_count"], 19)
        gateway.now = 1200
        data = runtime.poll_diagnostics()
        self.assertEqual(data["power_target_counts"], {"300": 21})
        self.assertEqual(data["fast_target_counts"], {})
        self.assertFalse(data["power_pilot"]["active"])
        self.assertFalse(data["fast_pacing_active"])

    async def test_pro_priority_poll_counts_only_real_total_power(self):
        gateway = _Gateway(interval=10)
        meter = coordinator.MeterCoordinator.__new__(coordinator.MeterCoordinator)
        meter.hass = gateway.runtime.hass
        meter.subentry = gateway.runtime.meters[0].subentry
        meter.priority = gateway.runtime.meters[0].priority
        meter.detail = gateway.runtime.meters[0].detail
        meter.fast_poll = None
        meter.unit = SimpleNamespace(read_holding_registers=AsyncMock())
        meter._identity = None
        meter._async_verify_identity = AsyncMock()
        meter._auto_format = True
        meter.analog_format = meter.energy_format = None
        meter.phases = (1, 2, 3)
        meter.export_energy_enabled = True
        meter._values = {"priority": {}, "detail": {}}
        meter._async_publish = Mock()

        readings = [SimpleNamespace(values={}), SimpleNamespace(values={("power", None): 0.0})]
        with patch.object(coordinator, "async_read_pm335_measurement_group", side_effect=readings):
            gateway.now = 0.1
            await gateway.runtime._async_dispatch(meter, "priority")
            self.assertIsNone(meter.last_priority_read)
            gateway.now = 10
            await gateway.runtime._async_dispatch(meter, "priority")

        snapshot = gateway.runtime.poll_diagnostics()
        self.assertIsNotNone(meter.last_priority_read)
        self.assertEqual(snapshot["outcomes"]["skipped"], 1)
        self.assertEqual(snapshot["outcomes"]["ok"], 1)
        self.assertEqual(snapshot["meters"][0]["last_power_sample_age_seconds"], 0)
