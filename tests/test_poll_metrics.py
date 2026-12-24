"""Offline tests for the gateway pilot's rolling measurements."""

import json
import unittest
from unittest.mock import patch

from custom_components.sw_satec_modbus.poll_metrics import GatewayPollMetrics


class GatewayPollMetricsTests(unittest.TestCase):
    def snapshot(self, metrics, now, *, target=10, fast=None, units=None):
        return metrics.snapshot(
            now,
            requested_power_interval=target,
            detail_interval=300,
            active_fast_units=fast if fast is not None else {},
            meter_units=units if units is not None else [1],
        )

    def test_occupancy_includes_failed_polls_and_clips_the_window(self):
        metrics = GatewayPollMetrics(0)
        metrics.record(1, "detail", 19, 22, "timeout")
        metrics.record(1, "priority", 30, 34, "communication_error")
        metrics.record(1, "priority", 100, 101, "skipped")
        metrics.record(2, "priority", 300, 301, "ok", True, 10)

        report = self.snapshot(metrics, 320, units=[1, 2])

        self.assertEqual(report["window_seconds"], 300)
        self.assertEqual(report["busy_seconds"], 8)
        self.assertEqual(report["occupancy_percent"], 2.667)
        self.assertEqual(report["polls_per_minute"], 0.8)
        self.assertEqual(report["timeout_percent"], 25)
        self.assertEqual(report["outcomes"]["timeout"], 1)
        self.assertEqual(report["outcomes"]["communication_error"], 1)
        self.assertEqual(report["outcomes"]["skipped"], 1)
        self.assertEqual(report["groups"]["detail"]["p95_duration_seconds"], 3)
        self.assertEqual(report["groups"]["priority"]["p95_duration_seconds"], 4)
        self.assertEqual(report["meters"][1]["last_power_sample_age_seconds"], 19)
        self.assertEqual(json.loads(json.dumps(report, allow_nan=False)), report)

    def test_gap_can_start_before_the_rolling_window(self):
        metrics = GatewayPollMetrics(0)
        metrics.record(1, "priority", 1, 2, "ok", True, 300)
        metrics.record(1, "priority", 302, 303, "ok", True, 300)

        report = self.snapshot(metrics, 305, target=300)

        self.assertEqual(report["poll_count"], 1)
        self.assertEqual(report["meters"][0]["power_cadence"]["p95_seconds"], 301)
        self.assertEqual(report["power_cadence"]["p95_to_target_ratio"], 1.003)
        later = self.snapshot(metrics, 604, target=300)
        self.assertIsNone(later["power_cadence"]["p95_to_target_ratio"])
        self.assertEqual(later["meters"][0]["last_power_sample_age_seconds"], 301)

    def test_power_gaps_include_failures_but_never_mix_targets_or_meters(self):
        metrics = GatewayPollMetrics(0)
        metrics.record(1, "priority", 1, 2, "ok", True, 10)
        metrics.record(1, "priority", 11, 12, "timeout", False, 5)
        metrics.record(1, "priority", 21, 22, "ok", True, 10)
        metrics.record(2, "priority", 22, 23, "ok", True, 10)
        metrics.record(1, "priority", 31, 32, "skipped", False, 10)
        metrics.record(1, "priority", 41, 42, "ok", True, 10)
        metrics.record(1, "priority", 43, 44, "ok", True, 5)
        metrics.record(1, "priority", 49, 50, "ok", True, 5)

        normal = self.snapshot(metrics, 50, units=[1, 2])
        fast = self.snapshot(metrics, 50, fast={1: 5}, units=[1, 2])

        self.assertEqual(normal["power_cadence"], {"sample_count": 1, "p95_to_target_ratio": 2})
        self.assertEqual(normal["meters"][0]["power_cadence"]["p95_seconds"], 20)
        self.assertEqual(fast["power_cadence"], {"sample_count": 1, "p95_to_target_ratio": 1.2})
        self.assertEqual(fast["meters"][0]["power_cadence"]["p95_seconds"], 6)
        self.assertEqual(fast["meters"][1]["power_cadence"]["sample_count"], 0)

    def test_p95_uses_the_nearest_rank(self):
        metrics = GatewayPollMetrics(0)
        metrics.record(1, "priority", 0, 1, "ok", True, 1)
        finished_at = 1
        for gap in [2] * 19 + [100]:
            finished_at += gap
            metrics.record(1, "priority", finished_at - 1, finished_at, "ok", True, 1)

        report = self.snapshot(metrics, finished_at, target=1)
        cadence = report["meters"][0]["power_cadence"]

        self.assertEqual(cadence["sample_count"], 20)
        self.assertEqual(cadence["p95_seconds"], 2)
        self.assertEqual(cadence["max_seconds"], 100)

    def test_capacity_limits_window_without_counting_discarded_time_as_idle(self):
        metrics = GatewayPollMetrics(0)
        with patch("custom_components.sw_satec_modbus.poll_metrics._MAX_POLLS", 2):
            metrics.record(1, "priority", 1, 2, "ok")
            metrics.record(1, "priority", 3, 4, "ok")
            metrics.record(1, "priority", 5, 6, "ok")

        report = self.snapshot(metrics, 6)

        self.assertTrue(report["window_limited_by_capacity"])
        self.assertEqual(report["window_seconds"], 4)
        self.assertEqual(report["poll_count"], 2)
        self.assertEqual(report["occupancy_percent"], 50)
        self.assertFalse(self.snapshot(metrics, 302)["window_limited_by_capacity"])

    def test_empty_snapshot_has_no_rates_before_observation_starts(self):
        metrics = GatewayPollMetrics(8)

        report = self.snapshot(metrics, 8)

        self.assertEqual(report["window_seconds"], 0)
        self.assertEqual(report["poll_count"], 0)
        self.assertIsNone(report["occupancy_percent"])
        self.assertIsNone(report["polls_per_minute"])
        self.assertIsNone(report["timeout_percent"])
