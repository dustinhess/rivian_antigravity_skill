"""Synthetic tests for adaptive trip planning without vehicle operations."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from vehicle_planning import plan


NOW = datetime(2026, 6, 1, 22, tzinfo=timezone.utc)


def status(**fields):
    return {
        "sample_at": NOW.isoformat(),
        "battery_soc_pct": 50,
        "charge_limit_pct": 70,
        "battery_capacity_kwh": 125,
        "range_miles": 140,
        "plugged_in": True,
        "charger_state": "charging_active",
        "cabin_temp_f": 71,
        "is_home": True,
        **fields,
    }


class VehiclePlanningTests(unittest.TestCase):
    def test_incomplete_itinerary_and_stale_telemetry_cannot_suggest_changes(self):
        unknown = plan(status(charge_limit_pct=100), [], NOW)
        self.assertIsNone(unknown["target_pct"])
        self.assertIsNone(unknown["charge_limit_suggestion_pct"])

        stale = plan(status(last_sync=NOW.isoformat(),
                            sample_at=(NOW - timedelta(hours=1)).isoformat()), [], NOW, miles=220)
        self.assertEqual(stale["target_pct"], 100)
        self.assertFalse(stale["telemetry_fresh"])
        self.assertFalse(stale["telemetry_usable"])
        self.assertIsNone(stale["charge_limit_suggestion_pct"])

    def test_last_known_dormant_telemetry_allows_suggestions(self):
        asleep = status(last_known=True, sample_at=(NOW - timedelta(hours=6)).isoformat(), charge_limit_pct=70)
        raise_plan = plan(asleep, [], NOW, miles=220)
        self.assertFalse(raise_plan["telemetry_fresh"])
        self.assertTrue(raise_plan["telemetry_usable"])
        self.assertEqual(raise_plan["charge_limit_suggestion_pct"], 100)

        lower_plan = plan({**asleep, "charge_limit_pct": 85}, [], NOW, miles=0)
        self.assertTrue(lower_plan["telemetry_usable"])
        self.assertEqual(lower_plan["charge_limit_suggestion_pct"], 70)

    def test_tiers_respect_direction_and_empty_calendar(self):
        for miles, limit, expected in ((0, 100, 70), (35, 85, None), (150, 100, None),
                                       (150, 70, 85), (230, 85, 100)):
            with self.subTest(miles=miles, limit=limit):
                result = plan(status(charge_limit_pct=limit), [], NOW, miles=miles)
                self.assertEqual(result["charge_limit_suggestion_pct"], expected)

    def test_fallback_and_weather(self):
        without_range = status(range_miles=None)
        self.assertEqual(plan(without_range, [], NOW, miles=70)["target_pct"], 70)
        cold = plan(without_range, [], NOW, miles=70, forecast_f=18)
        self.assertEqual(cold["target_pct"], 85)
        self.assertEqual(cold["target_basis"], "seasonal fallback")

        warm = plan(status(), [], NOW, miles=155, forecast_f=72)
        frozen = plan(status(), [], NOW, miles=155, forecast_f=0)
        self.assertEqual(warm["target_pct"], 85)
        self.assertEqual(frozen["target_pct"], 100)
        self.assertGreater(frozen["climate"]["lead_minutes"], warm["climate"]["lead_minutes"])

    def test_baseline_keeps_daily_observations_with_extra_samples(self):
        rows = []
        for i in range(6):
            at = NOW - timedelta(days=6 - i)
            for j in range(2):
                rows.append({
                    "at": (at + timedelta(hours=j)).isoformat(),
                    "capacity": 125,
                    "soc": 86 - 8 * i,
                    "odometer": 2000 + 20 * i,
                    "plugged": False,
                    "unplanned_miles": 8,
                })
        result = plan(status(), rows, NOW, miles=120)
        self.assertEqual(result["driving_baseline"]["kwh_per_mile"], 0.5)
        self.assertEqual(result["driving_baseline"]["typical_daily_miles"], 20)
        self.assertEqual(result["driving_baseline"]["daily_samples"], 5)
        self.assertEqual(result["driving_baseline"]["typical_unplanned_miles"], 8)
        self.assertEqual(result["estimated_total_miles"], 128)
        self.assertEqual(result["usable_miles_by_tier"]["85"], 175)
        self.assertEqual(result["range_sources"], ["displayed_range", "observed_driving"])

    def test_existing_schedule_window_limits_readiness(self):
        due = NOW + timedelta(hours=10)
        connected = status(time_to_end_of_charge_min=120)
        unknown = plan(connected, [], NOW, miles=30, departure=due)
        self.assertEqual(unknown["charging"]["continuous_minutes_required"], 120)
        self.assertIsNone(unknown["charging"]["ready_by_departure"])

        short = plan(connected, [], NOW, miles=30, departure=due, available_minutes=90)
        self.assertFalse(short["charging"]["ready_by_departure"])
        enough = plan(connected, [], NOW, miles=30, departure=due, available_minutes=720)
        self.assertTrue(enough["charging"]["ready_by_departure"])
        self.assertEqual(enough["charging"]["available_minutes"], 600)

    def test_observed_rate_matches_home_and_does_not_ignore_departure(self):
        samples = [{
            "at": (NOW - timedelta(minutes=30 - i * 15)).isoformat(),
            "capacity": 125, "soc": 46 + 2 * i,
            "plugged": True, "charging": True, "is_home": True,
        } for i in range(3)]
        due = NOW + timedelta(hours=2)
        result = plan(status(charger_state="ready"), samples, NOW, miles=35, departure=due)
        self.assertEqual(result["charging"]["net_kw"], 10)
        self.assertEqual(result["charging"]["continuous_minutes_required"], 150)
        self.assertFalse(result["charging"]["ready_by_departure"])
        for sample in samples:
            sample["is_home"] = False
        unverified = plan(status(charger_state="ready"), samples, NOW, miles=35, departure=due)
        self.assertIsNone(unverified["charging"]["continuous_minutes_required"])

    def test_fast_charging_estimate_does_not_assume_no_taper(self):
        samples = [{
            "at": (NOW - timedelta(minutes=30 - 15 * i)).isoformat(),
            "capacity": 125, "soc": 38 + 6 * i,
            "plugged": True, "charging": True, "is_home": True,
        } for i in range(3)]
        result = plan(status(), samples, NOW, miles=230,
                      departure=NOW + timedelta(hours=8), available_minutes=360)
        self.assertTrue(result["charging"]["duration_is_lower_bound"])
        self.assertIsNone(result["charging"]["ready_by_departure"])

    def test_invalid_values_remain_unknown_and_json_safe(self):
        result = plan(status(sample_at="invalid", battery_soc_pct=float("nan")), [
            {"at": "bad"}, {"at": NOW.isoformat(), "soc": True},
        ], NOW, miles=float("inf"), forecast_f=float("nan"))
        self.assertIsNone(result["trip_miles"])
        self.assertFalse(result["telemetry_fresh"])
        json.dumps(result, allow_nan=False)

    def test_climate_estimate_uses_elapsed_time_across_dst(self):
        now = datetime.fromisoformat("2026-03-08T01:45:00-06:00")
        due = "2026-03-08T03:10:00-05:00"
        result = plan(status(sample_at=now.isoformat()), [], now, miles=30, departure=due, forecast_f=0)
        self.assertEqual(result["climate"]["lead_minutes"], 20)
        self.assertEqual(result["climate"]["start_at"], "2026-03-08T07:50:00+00:00")


if __name__ == "__main__":
    unittest.main()
