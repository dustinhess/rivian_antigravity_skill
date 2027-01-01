"""Offline automation checks. Never load the user's session or dispatch a command."""
import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rivian_cli as cli
import vehicle_monitor as monitor


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.stamp = self.now.isoformat()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = {k: dict(value=v, timeStamp=self.stamp) for k, v in {
            "gearStatus": "park", "batteryLevel": 50, "batteryLimit": 85, "chargerState": "charging_ready",
            "chargerStatus": "not_connected", "batteryCapacity": 100, "distanceToEmpty": 200,
            "cabinClimateInteriorTemperature": 22, "vehicleMileage": 48000}.items()}
        self.state.update(gnssLocation=dict(latitude=1, longitude=1, timeStamp=self.stamp),
                          cloudConnection=dict(lastSync=self.stamp, isOnline=True))
        self.user = {"vehicles": [dict(id="private", name="test", vehicle=dict(model="test"))]}
        self.client = Mock()
        self.client.close = AsyncMock()
        self.client.get_vehicle_state = AsyncMock(return_value=Mock(json=AsyncMock(
            return_value={"data": {"vehicleState": self.state}})))
        changes = patch.multiple(cli, CONFIG_DIR=self.root, BATTERY_HEALTH_LOG_FILE=self.root/"battery.jsonl",
                                 _make_client=Mock(return_value=self.client), _load_session=Mock(return_value={}),
                                 _load_aliases=Mock(return_value={}), _load_home=Mock(return_value={"latitude":1,"longitude":1}),
                                 _fetch_user_info=AsyncMock(return_value=self.user))
        changes.start()
        self.addCleanup(changes.stop)

    def run_status(self, *argv):
        args = cli.build_parser().parse_args(["status", "--json", *argv])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(cli.cmd_status(args))
        return json.loads(out.getvalue())

    def test_plug_and_discovery(self):
        flags = ["--log-health", "--monitor", "--record", "--max-age-minutes", "60"]
        status = self.run_status(*flags)[0]
        self.assertEqual(status["monitor_findings"], ["home and unplugged"])
        self.user["vehicles"].append(dict(id="second", name="future"))
        self.assertTrue(self.run_status(*flags)[1]["new_vehicle"])
        self.user["vehicles"].pop()
        self.assertEqual(self.run_status(*flags)[0]["missing_vehicle_count"], 1)
        self.assertNotIn("private", (self.root/"fleet.json").read_text())
        self.assertEqual(len(json.loads(next(self.root.glob("observations-*.json")).read_text())["rows"]), 1)
        self.state["gnssLocation"]["timeStamp"] = "2020-01-01T00:00:00Z"
        status = self.run_status(*flags)[0]
        self.assertFalse(status["trip_ready"])
        self.assertNotIn("home and unplugged", status["monitor_findings"])

    def test_dormant_last_known_plug(self):
        flags = ["--monitor", "--max-age-minutes", "60"]
        def age(hours, plugged):
            at = (self.now - timedelta(hours=hours)).isoformat()
            for key in ("chargerState", "chargerStatus", "batteryLevel", "gearStatus", "gnssLocation"):
                self.state[key]["timeStamp"] = at
            self.state["chargerStatus"]["value"] = "connected" if plugged else "not_connected"
            self.state["chargerState"]["value"] = "charging_complete" if plugged else "charging_ready"
        # 1. Offline/asleep vehicle 6h old, plugged
        self.state["cloudConnection"]["isOnline"] = False
        age(6, True)
        status = self.run_status(*flags)[0]
        self.assertTrue(status["last_known"])
        self.assertEqual(status["monitor_findings"], [])
        self.assertTrue(status["limit_ready"])
        self.assertTrue(status["trip_ready"])
        # 2. Offline/asleep vehicle 6h old, unplugged
        age(6, False)
        self.assertEqual(self.run_status(*flags)[0]["monitor_findings"],
                         ["home and unplugged (last known, vehicle parked or asleep)"])
        # 3. Parked online R1T with 2h-old charger fields and 3-day-old batteryLimit
        age(2, True)
        self.state["cloudConnection"]["isOnline"] = True
        self.state["powerState"] = dict(value="ready", timeStamp=self.stamp)
        self.state["gearStatus"] = dict(value="park", timeStamp=(self.now - timedelta(hours=2)).isoformat())
        self.state["batteryLimit"]["timeStamp"] = (self.now - timedelta(days=3)).isoformat()
        status = self.run_status(*flags)[0]
        self.assertTrue(status["last_known"])
        self.assertEqual(status["monitor_findings"], [])
        self.assertTrue(status["limit_ready"])
        self.assertTrue(status["trip_ready"])
        # 4. Parked/asleep R2 with absent powerState, gearStatus, and chargerStatus
        self.state.pop("powerState", None)
        self.state.pop("gearStatus", None)
        self.state.pop("chargerStatus", None)
        self.state["chargerState"]["timeStamp"] = (self.now - timedelta(hours=7)).isoformat()
        self.state["batteryLevel"]["timeStamp"] = (self.now - timedelta(hours=7)).isoformat()
        self.state["gnssLocation"]["timeStamp"] = (self.now - timedelta(hours=7)).isoformat()
        status = self.run_status(*flags)[0]
        self.assertTrue(status["last_known"])
        self.assertEqual(status["monitor_findings"], [])
        # 5. Telemetry > 72h old (80h)
        self.state["chargerStatus"] = dict(value="connected", timeStamp=(self.now - timedelta(hours=80)).isoformat())
        self.state["gearStatus"] = dict(value="park", timeStamp=(self.now - timedelta(hours=80)).isoformat())
        age(80, True)
        status = self.run_status(*flags)[0]
        self.assertFalse(status["last_known"])
        self.assertEqual(status["monitor_findings"], ["incomplete or stale plug, battery or home telemetry"])
        # 6. Driving vehicle with 6h-old telemetry
        age(6, True)
        self.state["cloudConnection"]["isOnline"] = True
        self.state["gearStatus"]["value"] = "drive"
        status = self.run_status(*flags)[0]
        self.assertFalse(status["last_known"])
        self.assertFalse(status["limit_ready"])
        self.assertFalse(status["trip_ready"])
        self.assertEqual(status["monitor_findings"], ["incomplete or stale plug, battery or home telemetry"])

    def test_no_trip_and_limit_recheck(self):
        result = self.run_status("test", "--monitor", "--record", "--miles", "0")
        self.assertEqual(result["plan"]["charge_limit_suggestion_pct"], 70)
        args = cli.build_parser().parse_args("charge limit test 70 --expected-limit 85 --confirm".split())
        def check():
            asyncio.run(cli._guard_automation(self.client, {"id":"private", "name":"test", "vin":None,
                                                            "model":"test", "model_year":None}, args))
        check()
        self.state["batteryLimit"]["value"] = 100
        with self.assertRaises(SystemExit):
            check()
        self.state["gearStatus"]["value"] = "drive"
        self.assertIsNone(self.run_status("test", "--miles", "0")["plan"]["charge_limit_suggestion_pct"])

    def test_revalidate_and_consume(self):
        start = self.now + timedelta(minutes=25)
        path = self.root / "calendar.json"
        # Use a fixed UTC day even if the test starts right before local midnight.
        event = dict(id="event", status="confirmed", location="Test Road", start={"dateTime":start.isoformat()})
        path.write_text(json.dumps([event]))
        flags = ["test","--monitor","--record","--calendar-file",str(path),"--day",str(start.date()),
                 "--timezone","UTC","--fetched-at",self.stamp]
        candidate = self.run_status(*flags)["calendar"]["events"][0]
        flags.extend(["--event-key",candidate["key"],"--revision",candidate["revision"],"--drive-minutes","15"])
        result = self.run_status(*flags)["calendar"]
        self.assertEqual(result["status"], "ready")
        key = result["event"]["action_keys"]["navigation"]
        def consume(location, delay=0):
            monitor.action_window(self.root,"private",cli._read_json,cli._write_json,
                                  self.now+timedelta(minutes=delay),key=key,location=location)
        with self.assertRaises(SystemExit):
            consume("Other Road")
        with self.assertRaises(SystemExit):
            consume("Test Road", 4)
        consume("Test Road")
        with self.assertRaises(SystemExit):
            consume("Test Road")
        self.assertEqual(self.run_status(*flags)["calendar"]["actions"], ["climate"])
        event["location"] = "Other Road"
        path.write_text(json.dumps([event]))
        self.assertEqual(self.run_status(*flags)["calendar"]["status"], "event_changed")
        self.assertNotIn("Test Road",next(self.root.glob("actions-*.json")).read_text())

    def test_slow_charging(self):
        rows = []
        for n in range(5):
            for hour in (0, 1):
                rows.append(dict(at=(self.now - timedelta(days=5-n, hours=1-hour)).isoformat(),
                                 capacity=100, soc=40+hour*(2 if n==4 else 10), is_home=True,
                                 plugged=True, charging=True))
            if n != 4:
                rows.append(dict(at=(self.now - timedelta(days=5-n, hours=-1)).isoformat(), is_home=False))
        self.assertTrue(monitor.slow_charging(rows))

    def test_wait_result_validation_and_last_known_fault(self):
        self.assertIsNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": "ok"}}))
        self.assertIsNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": "success"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "timeout", "status": "unknown"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": "timeout"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": "undefined"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": None}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": {"progress": "complete", "status": "failed"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "parallax", "command": "x", "result": None}))
        self.assertIsNone(cli._check_wait_result({"transport": "legacy", "command": "x", "result": {"state": "PROCESSED"}}))
        self.assertIsNotNone(cli._check_wait_result({"transport": "legacy", "command": "x", "result": {"state": "TIMED_OUT"}}))
        status = {
            "last_known": True, "fresh": False, "location_fresh": False, "plug_known": True,
            "is_home": True, "plugged_in": True, "charger_state": "charging_faulted",
            "charger_status": "connected", "charger_derate_status": "NONE",
        }
        self.assertIn("reported charger fault or interruption", monitor.observe(status, [], self.now))
