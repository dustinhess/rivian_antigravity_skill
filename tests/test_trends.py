"""Synthetic Rivian trend tests."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from vehicle_trends import trends


def row(hours, **fields):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {"at": (start + timedelta(hours=hours)).isoformat(), **fields}


class VehicleTrendsTests(unittest.TestCase):
    def test_capacity_uses_distinct_timestamps_and_finite_values(self):
        result = trends([
            row(0, capacity=135),
            row(1, capacity=float("nan")),
            row(24 * 30, capacity=134),
            row(24 * 30, capacity=133),
        ])
        self.assertEqual(result["capacity"]["change_kwh"], -2)
        self.assertEqual(result["capacity"]["samples"], 2)

    def test_charging_rate_and_measured_efficiency(self):
        charging = {"charging": True, "plugged": True, "capacity": 125}
        result = trends([
            row(0, soc=44, **charging),
            row(0.25, soc=46, input_kwh=3, **charging),
            row(0.50, soc=48, input_kwh=3, **charging),
        ])
        self.assertEqual(result["observed_kw"], 10)
        self.assertEqual(result["observed_kw_at"], row(0.5)["at"])
        self.assertEqual(result["charging_efficiency_pct"], 83.3)

    def test_efficiency_and_rate_respect_evidence(self):
        charging = {"charging": True, "plugged": True, "capacity": 120}
        self.assertIsNone(trends([row(0, soc=44, **charging), row(3, soc=51, **charging)])["observed_kw"])
        samples = [row(0, soc=44, **charging), row(1, soc=51, **charging)]
        self.assertIsNone(trends(samples)["charging_efficiency_pct"])
        self.assertIsNone(trends(samples + [row(200)])["observed_kw"])
        self.assertIsNone(trends([row(0, soc=44, **charging), row(1, soc=51, input_kwh=1, **charging)])[
            "charging_efficiency_pct"
        ])

    def test_parked_loss_needs_a_stable_baseline_and_stationary_samples(self):
        samples = [row(n * 24, soc=80 - n, odometer=1234, plugged=False) for n in range(6)]
        after = row(6 * 24, soc=70, odometer=1234, plugged=False)
        result = trends(samples + [after])
        self.assertEqual(result["parked_consumption"]["baseline_pct_points_per_day"], 1)
        self.assertIn("Unplugged battery loss exceeded the parked baseline", result["alerts"])
        after["odometer"] += 1
        self.assertFalse(trends(samples + [after])["alerts"])

    def test_tire_alert_distinguishes_a_single_wheel_from_shared_drifts(self):
        wheels = {"front_left": 48, "front_right": 48, "rear_left": 48, "rear_right": 48}
        samples = [row(24 * day, psi=wheels) for day in range(3)]
        cold_weather = dict.fromkeys(wheels, 43)
        self.assertFalse(trends(samples + [row(72, psi=cold_weather)])["alerts"])
        cold_weather["rear_right"] = 39
        result = trends(samples + [row(72, psi=cold_weather)])
        self.assertEqual(result["tire_pressure"]["rear_right"]["change_psi"], -9)
        self.assertEqual(len(result["alerts"]), 1)
        self.assertIn("rear_right", result["alerts"][0])

    def test_missing_values_stay_unknown(self):
        result = trends([{}, {"at": "bad data"}, row(0)])
        self.assertIsNone(result["observed_kw"])
        self.assertIsNone(result["charging_efficiency_pct"])
        self.assertIsNone(result["parked_consumption"])
        self.assertEqual(result["alerts"], [])


if __name__ == "__main__":
    unittest.main()
