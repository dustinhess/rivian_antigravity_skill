import asyncio
import contextlib
import io
import json
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import rivian_cli  # noqa: E402


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload

    def raise_for_status(self):
        pass


class _FakeClient:
    def __init__(self, schedules, *, apply_write=True, read_payload=None, write_payload=None):
        self._schedules = schedules
        self.apply_write = apply_write
        self.read_payload = read_payload
        self.write_payload = write_payload
        self.read_calls = []
        self.set_calls = []
        self.closed = False

    async def get_charging_schedules(self, vehicle_id):
        self.read_calls.append(vehicle_id)
        if self.read_payload is not None:
            return _FakeResponse(self.read_payload)
        return _FakeResponse(
            {"data": {"getVehicle": {"chargingSchedules": self._schedules}}}
        )

    async def set_charging_schedules(self, vehicle_id, schedules):
        self.set_calls.append((vehicle_id, schedules))
        if self.write_payload is not None:
            return _FakeResponse(self.write_payload)
        if self.apply_write:
            self._schedules = schedules
        return _FakeResponse(
            {"data": {"setChargingSchedules": {"__typename": "Result", "success": True}}}
        )

    async def close(self):
        self.closed = True


class ChargingSchedulesTests(unittest.TestCase):
    def setUp(self):
        self.sample_schedules = [
            {
                "__typename": "ChargingSchedule",
                "weekDays": ["Monday", "Tuesday"],
                "startTime": 0,
                "duration": 1440,
                "location": {"__typename": "Location", "latitude": 37.7, "longitude": -122.4},
                "amperage": 20,
                "enabled": False,
            },
            {
                "__typename": "ChargingSchedule",
                "weekDays": ["Wednesday"],
                "startTime": 1320,
                "duration": 600,
                "location": {"__typename": "Location", "latitude": 37.8, "longitude": -122.3},
                "amperage": 48,
                "enabled": False,
            },
        ]
        self.fake_user_info = {
            "vehicles": [
                {
                    "id": "veh-1",
                    "name": "Truck",
                    "vin": "1TEST000000000001",
                    "vehicle": {"model": "R1T", "modelYear": 2022},
                }
            ]
        }

    def test_parser_flags_and_mutual_exclusion(self):
        parser = rivian_cli.build_parser()
        args_list = parser.parse_args(["charging-schedules", "r1"])
        self.assertFalse(args_list.clear)
        self.assertIsNone(args_list.delete)

        args_clear = parser.parse_args(["charging-schedules", "r1", "--clear", "--dry-run"])
        self.assertTrue(args_clear.clear)
        self.assertTrue(args_clear.dry_run)

        args_del = parser.parse_args(["charging-schedules", "r1", "--delete", "1", "2", "--confirm"])
        self.assertEqual(args_del.delete, [1, 2])
        self.assertTrue(args_del.confirm)

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["charging-schedules", "r1", "--clear", "--delete", "1"])

    def test_sanitize_strips_typename(self):
        cleaned = rivian_cli._sanitize_charging_schedule(self.sample_schedules[0])
        self.assertNotIn("__typename", cleaned)
        self.assertNotIn("__typename", cleaned["location"])
        self.assertEqual(cleaned["amperage"], 20)
        self.assertEqual(cleaned["location"]["latitude"], 37.7)

    def _run_cmd(self, argv, fake_client):
        parser = rivian_cli.build_parser()
        args = parser.parse_args(argv)
        buf = io.StringIO()
        with (
            mock.patch.object(rivian_cli, "_load_session", return_value={}),
            mock.patch.object(rivian_cli, "_make_client", return_value=fake_client),
            mock.patch.object(rivian_cli, "_fetch_user_info", new=mock.AsyncMock(return_value=self.fake_user_info)),
            mock.patch.object(rivian_cli, "_load_aliases", return_value={"r1": "veh-1"}),
            contextlib.redirect_stdout(buf),
        ):
            asyncio.run(rivian_cli.cmd_charging_schedules(args))
        return buf.getvalue()

    def _preview(self, *operation, vehicle="r1"):
        return json.loads(self._run_cmd(
            ["charging-schedules", vehicle, *operation, "--dry-run", "--json"],
            _FakeClient(self.sample_schedules),
        ))["preview_id"]

    def test_clear_dry_run_does_not_write(self):
        fake_client = _FakeClient(self.sample_schedules)
        out = self._run_cmd(
            ["charging-schedules", "r1", "--clear", "--dry-run"],
            fake_client,
        )
        self.assertEqual(fake_client.set_calls, [])
        self.assertIn("DRY RUN", out)
        self.assertIn('"preview_id":', out)
        self.assertIn('"removing_count": 2', out)
        self.assertIn('"index": 1', out)
        self.assertNotIn("latitude", out)

    def test_clear_confirm_passes_empty_list_and_verifies(self):
        fake_client = _FakeClient(self.sample_schedules)
        preview_id = self._preview("--clear")
        out = self._run_cmd(
            ["charging-schedules", "r1", "--clear", "--confirm", "--preview-id", preview_id, "--json"],
            fake_client,
        )
        self.assertEqual(fake_client.set_calls, [("veh-1", [])])
        parsed = json.loads(out)
        self.assertEqual(parsed["removed_count"], 2)
        self.assertEqual(parsed["remaining_count"], 0)
        self.assertTrue(parsed["verified"])
        self.assertEqual(fake_client.read_calls, ["veh-1", "veh-1"])

    def test_delete_single_confirm_sanitizes_remaining(self):
        fake_client = _FakeClient(self.sample_schedules)
        preview_id = self._preview("--delete", "2")
        self._run_cmd(
            ["charging-schedules", "r1", "--delete", "2", "--confirm", "--preview-id", preview_id],
            fake_client,
        )
        self.assertEqual(len(fake_client.set_calls), 1)
        vehicle_id, remaining = fake_client.set_calls[0]
        self.assertEqual(vehicle_id, "veh-1")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["amperage"], 20)
        self.assertNotIn("__typename", remaining[0])
        self.assertNotIn("__typename", remaining[0]["location"])

    def test_delete_out_of_range_raises(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run_cmd(
                ["charging-schedules", "r1", "--delete", "3", "--confirm"],
                _FakeClient(self.sample_schedules),
            )
        self.assertIn("Valid range is 1..2", str(ctx.exception))

    def test_each_operation_requires_a_preview_id(self):
        for operation in (["--clear"], ["--delete", "1"]):
            with self.subTest(operation=operation):
                fake_client = _FakeClient(self.sample_schedules)
                with self.assertRaisesRegex(SystemExit, "matching --preview-id"):
                    self._run_cmd(["charging-schedules", "r1", *operation, "--confirm"], fake_client)
                self.assertEqual(fake_client.set_calls, [])

    def test_confirmation_rejects_reordering_edits_and_different_indices(self):
        preview_id = self._preview("--delete", "2")
        new_location = {**self.sample_schedules[0]["location"], "longitude": -122.5}
        updated = [{**self.sample_schedules[0], "location": new_location}, self.sample_schedules[1]]
        for index, schedules in (
            ("2", list(reversed(self.sample_schedules))),
            ("2", updated),
            ("1", self.sample_schedules),
        ):
            with self.subTest(index=index, schedules=schedules):
                fake_client = _FakeClient(schedules)
                with self.assertRaisesRegex(SystemExit, "matching --preview-id"):
                    self._run_cmd(
                        ["charging-schedules", "r1", "--delete", index, "--confirm", "--preview-id", preview_id],
                        fake_client,
                    )
                self.assertEqual(fake_client.set_calls, [])

    def test_confirmation_rejects_different_vehicle_or_operation(self):
        preview_id = self._preview("--delete", "1", "2")
        fake_client = _FakeClient(self.sample_schedules)
        with self.assertRaisesRegex(SystemExit, "matching --preview-id"):
            self._run_cmd(
                ["charging-schedules", "r1", "--clear", "--confirm", "--preview-id", preview_id], fake_client
            )
        self.fake_user_info["vehicles"][0]["id"] = "veh-2"
        with self.assertRaisesRegex(SystemExit, "matching --preview-id"):
            self._run_cmd(
                ["charging-schedules", "Truck", "--delete", "1", "2", "--confirm", "--preview-id", preview_id],
                fake_client,
            )
        self.assertEqual(fake_client.set_calls, [])

    def test_malformed_reads_are_not_treated_as_empty_schedules(self):
        preview_id = self._preview("--clear")
        for data in (
            None, {}, {"getVehicle": None}, {"getVehicle": {}},
            {"getVehicle": {"chargingSchedules": None}},
            {"getVehicle": {"chargingSchedules": [{}, self.sample_schedules[1]]}},
        ):
            with self.subTest(data=data):
                fake_client = _FakeClient(None, read_payload={"data": data})
                with self.assertRaisesRegex(SystemExit, "read complete Rivian charging schedules"):
                    self._run_cmd(
                        ["charging-schedules", "r1", "--clear", "--confirm", "--preview-id", preview_id],
                        fake_client,
                    )
                self.assertEqual(fake_client.set_calls, [])

    def test_partial_reads_and_rejected_writes_report_redacted_errors(self):
        preview_id = self._preview("--clear")
        argv = ["charging-schedules", "r1", "--clear", "--confirm", "--preview-id", preview_id]
        errors = [{"message": "sensitive vehicle data"}]
        fake_client = _FakeClient(self.sample_schedules, read_payload={
            "errors": errors, "data": {"getVehicle": {"chargingSchedules": self.sample_schedules}},
        })
        with self.assertRaisesRegex(SystemExit, r"^Error: Unable to read complete Rivian charging schedules\.$"):
            self._run_cmd(argv, fake_client)
        self.assertEqual(fake_client.set_calls, [])

        fake_client = _FakeClient(self.sample_schedules, write_payload={
            "errors": errors, "data": {"setChargingSchedules": {"success": True}},
        })
        with self.assertRaisesRegex(
            SystemExit, r"^Error: Rivian did not confirm the update\. Check current schedules before retrying\.$",
        ):
            self._run_cmd(argv, fake_client)
        self.assertEqual(fake_client.set_calls, [("veh-1", [])])
        self.assertEqual(fake_client.read_calls, ["veh-1"])

    def test_library_errors_and_warnings_are_redacted(self):
        fake_client = _FakeClient(self.sample_schedules)
        logger = logging.getLogger(rivian_cli.Rivian.__module__)

        async def fail_read(vehicle_id):
            logger.warning("sensitive vehicle data")
            raise rivian_cli.RivianApiException("sensitive vehicle data")

        fake_client.get_charging_schedules = fail_read
        with self.assertNoLogs(logger, level="WARNING"):
            with self.assertRaisesRegex(
                SystemExit, r"^Error: Unable to read complete Rivian charging schedules\.$",
            ):
                self._run_cmd(["charging-schedules", "r1"], fake_client)
        self.assertTrue(fake_client.closed)
        self.assertEqual(fake_client.set_calls, [])

    def test_success_response_without_matching_readback_is_unverified(self):
        preview_id = self._preview("--clear")
        fake_client = _FakeClient(self.sample_schedules, apply_write=False)
        with self.assertRaisesRegex(SystemExit, "Could not verify the update"):
            self._run_cmd(
                ["charging-schedules", "r1", "--clear", "--confirm", "--preview-id", preview_id],
                fake_client,
            )
        self.assertEqual(fake_client.set_calls, [("veh-1", [])])
        self.assertEqual(fake_client.read_calls, ["veh-1", "veh-1"])


if __name__ == "__main__":
    unittest.main()
