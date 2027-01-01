import asyncio
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rivian_cli as cli


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.args = cli.build_parser().parse_args(["trip-plan", "vehicle", "--arrival", "2027-03-14T03:10:00-05:00",
                                                   "--timezone", "America/Chicago", "--airport", "ORD"])
        self.now = datetime(2027, 3, 14, 3, tzinfo=timezone.utc)
        self.state = dict(plugged_in=True, battery_soc_pct=75, charge_limit_pct=85,
                          charger_state="charging_active", battery_capacity_kwh=100)

    def test_eta_and_clock_change(self):
        result = cli._trip_plan(dict(self.state, time_to_end_of_charge_min=30), {}, self.args, self.now)
        self.assertEqual(result["minutes"], 30)
        self.assertTrue(result["climate_at"].endswith("01:50-06:00"))
        self.assertEqual(result["airport"], "ORD")

    def test_observed_and_stale_rate(self):
        sample = {"observed_kw_at": self.now.isoformat(), "observed_kw": 10}
        self.assertEqual(cli._trip_plan(self.state, sample, self.args, self.now)["minutes"], 60)
        sample["observed_kw_at"] = "2025-01-01T00:00Z"
        self.assertEqual(cli._trip_plan(self.state, sample, self.args, self.now)["minutes"], 150)

    def test_missing_power(self):
        for change in ({"plugged_in":False}, {"plugged_in":None}, {"battery_capacity_kwh":None}, {"battery_soc_pct":90}):
            self.assertIsNone(cli._trip_plan(dict(self.state, **change), {}, self.args, self.now)["charge_at"])

    def test_ambiguous_time(self):
        self.args.arrival = "2027-03-14T03:00"
        with self.assertRaises(SystemExit):
            cli._trip_plan(self.state, {}, self.args, self.now)

    def test_dynamic_features_and_stale_telemetry(self):
        fake = Mock()
        fake.close = AsyncMock()
        fake.get_vehicle_state = AsyncMock(return_value=Mock(json=AsyncMock(return_value={
            "data":{"vehicleState":{"batteryLevel":{"value":60, "timeStamp":"2020-01-01T12:00Z"}}}})))
        info = {"vehicles":[{"id":"private-id", "name":"Car", "vin":"private-vin",
                            "vehicle":{"vehicleState":{"supportedFeatures":[{"name":"future_feature","status":"AVAILABLE"}]}}}]}
        with patch.object(cli, "_read_json", return_value={}), patch.object(cli, "_make_client", return_value=fake), \
             patch.object(cli, "_fetch_user_info", AsyncMock(return_value=info)), patch.object(cli, "_write_json") as write, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(cli.cmd_discovery(cli.build_parser().parse_args(["discover", "--record"])))
        write.assert_not_called()
        self.assertNotIn("private-", out.getvalue())
        result = json.loads(out.getvalue())["vehicles"][0]
        self.assertIn("future_feature", result["features"])
        self.assertFalse(result["fresh"])
        self.assertNotIn("gnssLocation", result["telemetry"])

    def test_gql_state_validation_and_discovery_guards(self):
        with self.assertRaises(SystemExit) as cm:
            cli._check_gql_vehicle_state(
                {"data": {"vehicleState": {"batteryLevel": {"value": 80}}}, "errors": [{"message": "partial fault", "path": ["secret"]}]},
                "Vehicle",
            )
        self.assertIn("partial fault", str(cm.exception))
        self.assertNotIn("secret", str(cm.exception))
        with self.assertRaises(SystemExit):
            cli._check_gql_vehicle_state({"data": {"vehicleState": {}}}, "Vehicle")
        with self.assertRaises(SystemExit):
            asyncio.run(cli.cmd_discovery(cli.build_parser().parse_args(["discover", "--max-age-minutes", "0"])))

    def test_drive_time_fails_when_drive_details_missing(self):
        fake = Mock()
        fake.close = AsyncMock()
        fake.get_vehicle_state = AsyncMock(return_value=Mock(json=AsyncMock(return_value={
            "data": {"vehicleState": {"gnssLocation": {"latitude": 37.7749, "longitude": -122.4194}}}
        })))
        fake.search_places = AsyncMock(return_value=[{"name": "Place", "location": {"formattedAddress": "123 Main St"}}])
        info = {"vehicles": [{"id": "vid", "name": "Vehicle", "vehicle": {"vehicleState": {}}}]}
        with patch.object(cli, "_load_session", return_value={"access_token": "tok"}), \
             patch.object(cli, "_load_aliases", return_value={"vehicle": "vid"}), \
             patch.object(cli, "_make_client", return_value=fake), \
             patch.object(cli, "_fetch_user_info", AsyncMock(return_value=info)):
            with self.assertRaises(SystemExit):
                asyncio.run(cli.cmd_drive_time(cli.build_parser().parse_args(["drive-time", "vehicle", "123 Main St", "--json"])))
