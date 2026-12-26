"""Exercise the scheduled planner against synthetic Calendar responses."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from trip_events import arrival_buffer_minutes, calendar_candidates, revalidate_trigger, trip_timing


PLANNED_AT = datetime(2026, 12, 23, 9, tzinfo=timezone.utc)
FIRE_AT = datetime(2026, 12, 23, 15, 7, tzinfo=timezone.utc)
DAY = "2026-12-23"
ZONE = "America/Chicago"


def row(identifier="event-1", **changes):
    event = {
        "id": identifier,
        "status": "confirmed",
        "start": {"dateTime": "2026-12-23T10:00:00-06:00"},
        "end": {"dateTime": "2026-12-23T11:00:00-06:00"},
        "location": "123 Example Avenue",
    }
    event.update(changes)
    return event


def plan(payload, **options):
    args = dict(day=DAY, timezone_name=ZONE, fetched_at=PLANNED_AT, now=PLANNED_AT)
    return calendar_candidates(payload, **(args | options))


def expected_for(event):
    candidate = plan([event])["events"][0]
    return {k: candidate[k] for k in ("key", "revision")}


def fire(payload, expected, now=FIRE_AT, **options):
    args = dict(day=DAY, timezone_name=ZONE, fetched_at=now, now=now, drive_minutes=30)
    return revalidate_trigger(payload, expected, **(args | options))


class TripEventsTests(unittest.TestCase):
    def test_only_timed_physical_events_on_local_day(self):
        late = row("late", start="2026-12-24T00:30:00Z", end="2026-12-24T02:00:00Z")
        past_day = row("yesterday", start="2026-12-23T02:00:00Z", end="2026-12-23T03:00:00Z")
        virtual = row("remote", location="Microsoft Teams Meeting")
        blocked = row("blocked", eventType="outOfOffice")
        all_day = row("all", start={"date": DAY})
        result = plan({"items": [late, past_day, virtual, blocked, all_day, row()]})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["rejected"], 0)
        self.assertEqual([event["start"] for event in result["events"]],
                         ["2026-12-23T16:00:00+00:00", "2026-12-24T00:30:00+00:00"])

    def test_incomplete_stale_and_invalid_payloads(self):
        self.assertEqual(plan({"events": [], "nextPageToken": "opaque"})["status"], "incomplete_snapshot")
        self.assertEqual(plan([row()], limit=1)["status"], "incomplete_snapshot")
        self.assertEqual(plan([row()], fetched_at=PLANNED_AT - timedelta(minutes=4))["status"], "stale_snapshot")
        self.assertEqual(plan([row()], fetched_at=PLANNED_AT + timedelta(seconds=1))["status"], "stale_snapshot")
        self.assertEqual(plan([row()], fetched_at=PLANNED_AT.replace(tzinfo=None))["status"], "stale_snapshot")
        self.assertEqual(plan({"items": [], "error": {"message": "internal"}})["status"], "invalid_snapshot")
        self.assertEqual(plan({"kind": "calendar#events"})["events"], [])

    def test_missing_identity_or_unknown_location_is_not_clear_calendar(self):
        result = plan([
            row(None), row("undecided", location="TBD"), row("tentative", status="tentative"),
            row("unanswered", attendees=[{"self": True, "responseStatus": "needsAction"}]),
            row("link", location="https://example.invalid/"),
        ])
        self.assertEqual(result["events"], [])
        self.assertEqual(result["rejected"], 5)

    def test_missing_changed_canceled_or_moved_event(self):
        expected = expected_for(row())
        self.assertEqual(fire([], expected)["status"], "missing_or_canceled")
        self.assertEqual(fire([row(status="cancelled")], expected)["status"], "missing_or_canceled")
        self.assertEqual(fire([row(location="456 Example Avenue")], expected)["status"], "event_changed")
        self.assertEqual(fire([row(start="2026-12-23T10:30:00-06:00")], expected)["status"], "event_changed")
        self.assertEqual(fire([row(location="Remote")], expected)["status"], "event_changed")
        self.assertEqual(fire([row(end="2026-12-23T12:00:00-06:00")], expected)["status"], "event_changed")

    def test_conflicting_duplicates_and_simultaneous_destinations(self):
        expected = expected_for(row())
        for events in (
            [row(), row(location="456 Example Avenue")],
            [row(), row("second-event", location="456 Example Avenue")],
            [row(), row(status="cancelled")],
            [row(status="cancelled"), row()],
        ):
            with self.subTest(events=events):
                self.assertEqual(fire(events, expected)["status"], "ambiguous_event")

    def test_recurring_occurrences_have_independent_keys(self):
        event = row(recurringEventId="series", originalStartTime={"dateTime": "2026-12-23T09:00:00-06:00"})
        updated = event | {"id": "server-changed-id", "start": "2026-12-23T10:30:00-06:00"}
        different = event | {"originalStartTime": {"dateTime": "2026-12-23T10:00:00-06:00"}}
        first, moved, second = [plan([record])["events"][0] for record in (event, updated, different)]
        self.assertEqual(first["key"], moved["key"])
        self.assertNotEqual(first["revision"], moved["revision"])
        self.assertEqual(first["action_keys"], moved["action_keys"])
        self.assertNotEqual(first["action_keys"], second["action_keys"])
        self.assertEqual(fire([updated], expected_for(event))["status"], "event_changed")
        self.assertEqual(plan([row(recurringEventId="series")])["rejected"], 1)

    def test_dst_offset_free_gap_and_ambiguity(self):
        opts = dict(day="2026-11-01", fetched_at="2026-11-01T05:00:00Z", now="2026-11-01T05:00:00Z")
        wall = {"dateTime": "2026-11-01T01:30:00", "timeZone": ZONE}
        self.assertEqual(plan([row(start=wall, end=None)], **opts)["rejected"], 1)
        offset = wall | {"dateTime": "2026-11-01T01:30:00-06:00"}
        event = plan([row(start=offset, end=None)], **opts)["events"][0]
        self.assertEqual(trip_timing(event, drive_minutes=40, climate_minutes=15)["trigger_at"],
                         "2026-11-01T06:26:00+00:00")
        spring = dict(day="2026-03-08", fetched_at="2026-03-08T06:00:00Z", now="2026-03-08T06:00:00Z")
        gap = row(start={"dateTime": "2026-03-08T02:30:00", "timeZone": ZONE}, end=None)
        self.assertEqual(plan([gap], **spring)["rejected"], 1)

    def test_recompute_trigger_and_treat_actions_independently(self):
        expected = expected_for(row())
        ready = fire([row()], expected)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["actions"], ["climate", "navigation"])
        keys = ready["event"]["action_keys"]
        self.assertRegex(keys["climate"], r"^[a-f0-9]{64}$")
        self.assertNotIn("event-1", str(ready))
        partial = fire([row()], expected, completed_actions=[keys["climate"]])
        self.assertEqual(partial["actions"], ["navigation"])
        done = fire([row()], expected, completed_actions=keys.values())
        self.assertEqual(done["status"], "already_completed")
        delayed = fire([row()], expected, climate_minutes=10)
        self.assertEqual(delayed["status"], "reschedule")
        self.assertEqual(delayed["trigger_at"], "2026-12-23T15:12:00+00:00")
        self.assertEqual(fire([row()], expected, drive_minutes=45)["status"], "late")
        self.assertEqual(fire([row()], expected, drive_minutes=float("nan"))["status"], "invalid_route")

    def test_late_wakeup_before_departure_still_fires(self):
        expected = expected_for(row())
        # drive_minutes=30 -> early=8, departure=15:22Z, trigger=15:07Z.
        # Waking up 10 min after trigger (still 5 min before departure) should fire.
        late_but_pre_departure = datetime(2026, 12, 23, 15, 17, tzinfo=timezone.utc)
        self.assertEqual(fire([row()], expected, now=late_but_pre_departure)["status"], "ready")
        past_departure = datetime(2026, 12, 23, 15, 23, tzinfo=timezone.utc)
        self.assertEqual(fire([row()], expected, now=past_departure)["status"], "late")

    def test_early_arrival_buffer_scales_with_drive_time(self):
        cases = ((0, 5), (10, 5), (15, 5), (30, 8), (40, 9), (45, 10), (90, 10))
        for drive_minutes, expected_buffer in cases:
            with self.subTest(drive_minutes=drive_minutes):
                self.assertEqual(arrival_buffer_minutes(drive_minutes), expected_buffer)
        event = plan([row()])["events"][0]
        timing = trip_timing(event, drive_minutes=30, climate_minutes=15)
        self.assertEqual(timing["early_minutes"], 8)
        self.assertEqual(timing["target_arrival_at"], "2026-12-23T15:52:00+00:00")
        self.assertEqual(timing["departure_at"], "2026-12-23T15:22:00+00:00")
        self.assertEqual(timing["trigger_at"], "2026-12-23T15:07:00+00:00")
        no_buffer = trip_timing(event, drive_minutes=30, climate_minutes=15, early_minutes=0)
        self.assertEqual(no_buffer["departure_at"], "2026-12-23T15:30:00+00:00")
        self.assertEqual(no_buffer["trigger_at"], "2026-12-23T15:15:00+00:00")


if __name__ == "__main__":
    unittest.main()
