"""Plan and recheck automatic trip preparation from fresh calendar snapshots."""

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SNAPSHOT_MAX_AGE = timedelta(minutes=3)
SKIP_TYPES = {"birthday", "focusTime", "outOfOffice", "workingLocation"}
VIRTUAL = re.compile(
    r"^(?:(?:via|join)\s+)?(?:online|virtual|remote|zoom|google meet|microsoft teams|"
    r"teams|webex|phone|video|conference call)(?:\s+(?:video\s+)?(?:meeting|call|conference|link))?"
    r"(?:$|\s*[:(/-])",
    re.IGNORECASE,
)


def _utc(value):
    """Normalize timestamps with explicit offsets, keeping DST arithmetic in UTC."""
    if isinstance(value, str):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _event_time(value):
    """Check offset-free event times against their named zone for DST ambiguity."""
    if isinstance(value, str):
        return _utc(value)
    if not isinstance(value, dict):
        return None
    raw = value.get("dateTime")
    if (stamp := _utc(raw)) is not None:
        return stamp
    if not isinstance(raw, str) or "T" not in raw or not isinstance(value.get("timeZone"), str):
        return None
    try:
        wall = datetime.fromisoformat(raw)
        zone = ZoneInfo(value["timeZone"])
        choices = set()
        for fold in (0, 1):
            candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                choices.add(candidate)
        return choices.pop() if len(choices) == 1 else None
    except (OverflowError, ValueError, ZoneInfoNotFoundError):
        return None


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode("utf-8")).hexdigest()


def _occurrence_key(event):
    """Use a recurring occurrence's original start even when the event is moved."""
    series = event.get("recurringEventId")
    if isinstance(series, str) and series:
        original = event.get("originalStartTime")
        if (stamp := _event_time(original)) is not None:
            return _digest("series", series, stamp.isoformat())
        if isinstance(original, dict) and isinstance(original.get("date"), str):
            try:
                original_day = date.fromisoformat(original["date"])
                return _digest("series", series, original_day.isoformat())
            except ValueError:
                return None
        return None
    if event.get("recurrence"):
        return None
    identifier = event.get("id")
    return _digest("event", identifier) if isinstance(identifier, str) and identifier.strip() else None


def _place(value):
    """Keep location text separate from virtual meeting links and placeholders."""
    if value is None or value == "":
        return None, False
    if not isinstance(value, str) or any(ord(c) < 32 and not c.isspace() for c in value):
        return None, True
    place = " ".join(value.split())
    if not place or VIRTUAL.match(place):
        return None, False
    if place.rstrip(".").casefold() in {"tbd", "tba", "unknown", "n/a", "none"}:
        return None, True
    if "://" in place or not any(c.isalpha() for c in place):
        return None, True
    return place, False


def _calendar_rows(payload, limit):
    """Recognize CLI event arrays and Calendar responses, including pagination flags."""
    if isinstance(payload, dict):
        if payload.get("error"):
            return None, "invalid_snapshot"
        if any(payload.get(key) for key in ("nextPageToken", "next_page_token", "hasMore", "truncated")):
            return None, "incomplete_snapshot"
        implicit_empty = [] if payload.get("kind") == "calendar#events" else None
        payload = payload.get("items", payload.get("events", implicit_empty))
    if not isinstance(payload, list):
        return None, "invalid_snapshot"
    if limit is not None:
        if type(limit) is not int or limit < 1:
            return None, "invalid_snapshot"
        if len(payload) >= limit:
            return None, "incomplete_snapshot"
    return payload, "ok"


def calendar_candidates(payload, *, fetched_at, day, timezone_name, now=None, limit=None):
    """Return same-day physical trips and opaque state for rejected candidates."""
    result = dict(status="ok", events=[], rejected=0, event_states={})
    now = datetime.now(timezone.utc) if now is None else _utc(now)
    stamp = _utc(fetched_at)
    if now is None or stamp is None or not timedelta(0) <= now - stamp <= SNAPSHOT_MAX_AGE:
        return dict(result, status="stale_snapshot")
    try:
        day = date.fromisoformat(day) if isinstance(day, str) else day
        if type(day) is not date:
            raise ValueError("invalid day")
        zone = ZoneInfo(timezone_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return dict(result, status="invalid_calendar_window")
    rows, result["status"] = _calendar_rows(payload, limit)
    if rows is None:
        return result

    events, states = {}, result["event_states"]
    for row in rows:
        if not isinstance(row, dict):
            result["rejected"] += 1
            continue
        key = _occurrence_key(row)
        status = row.get("status")
        if status in ("cancelled", "canceled"):
            if key:
                states[key] = "ambiguous_event" if key in events else "missing_or_canceled"
            continue
        attendees = row.get("attendees")
        own_response = [
            a.get("responseStatus") for a in attendees if isinstance(a, dict) and a.get("self") is True
        ] if isinstance(attendees, list) else []
        event_type = row.get("eventType")
        if (isinstance(event_type, str) and event_type in SKIP_TYPES) or "declined" in own_response:
            if key:
                states[key] = "event_changed"
            continue
        raw_start = row.get("start")
        if isinstance(raw_start, dict) and raw_start.get("date") and not raw_start.get("dateTime"):
            continue
        if isinstance(raw_start, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_start):
            continue
        place, unclear_place = _place(row.get("location"))
        if place is None:
            if key:
                states[key] = "event_changed"
            result["rejected"] += int(unclear_place)
            continue
        start = _event_time(raw_start)
        unsure = "tentative" in own_response or "needsAction" in own_response
        if not key or start is None or status not in (None, "confirmed") or unsure:
            if key:
                states[key] = "ambiguous_event"
            result["rejected"] += 1
            continue
        if start.astimezone(zone).date() != day:
            states[key] = "event_changed"
            continue
        end = _event_time(row.get("end"))
        if end is not None and end <= start:
            states[key] = "ambiguous_event"
            result["rejected"] += 1
            continue
        end_text = end.isoformat() if end else None
        event = dict(key=key, revision=_digest(key, start.isoformat(), end_text, place.casefold()),
                     location=place, start=start.isoformat(), end=end_text,
                     action_keys={action: _digest(key, action) for action in ("climate", "navigation")})
        previous = events.get(key)
        if key in states or (previous and previous["revision"] != event["revision"]):
            states[key] = "ambiguous_event"
        events[key] = event

    # Distinct locations at the same start time give no reliable destination.
    by_start = {}
    for event in events.values():
        if event["key"] not in states:
            by_start.setdefault(event["start"], []).append(event)
    for group in by_start.values():
        if len({event["location"].casefold() for event in group}) > 1:
            states.update((event["key"], "ambiguous_event") for event in group)
    result["rejected"] += sum(key in states for key in events)
    result["events"] = sorted((event for key, event in events.items() if key not in states),
                              key=lambda event: (event["start"], event["key"]))
    return result


def _duration(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)


def arrival_buffer_minutes(drive_minutes):
    """Return a 5-10 minute early-arrival buffer scaled by drive duration."""
    if drive_minutes <= 15:
        return 5
    if drive_minutes >= 45:
        return 10
    return round(5 + (drive_minutes - 15) * 5 / 30)


def trip_timing(candidate, *, drive_minutes, climate_minutes=15, early_minutes=None):
    """Project departure, target arrival, and trigger times from route and climate lead."""
    start = _utc(candidate.get("start"))
    if start is None or not _duration(drive_minutes, 24 * 60) or not _duration(climate_minutes, 60):
        raise ValueError("invalid start or trip duration")
    if early_minutes is None:
        early_minutes = arrival_buffer_minutes(drive_minutes)
    elif not _duration(early_minutes, 60):
        raise ValueError("invalid early arrival buffer")
    target_arrival = start - timedelta(minutes=early_minutes)
    departure = target_arrival - timedelta(minutes=drive_minutes)
    trigger = departure - timedelta(minutes=climate_minutes)
    return dict(
        early_minutes=early_minutes,
        target_arrival_at=target_arrival.isoformat(),
        departure_at=departure.isoformat(),
        trigger_at=trigger.isoformat(),
    )


def revalidate_trigger(payload, expected, *, fetched_at, day, timezone_name,
                       now=None, limit=None, drive_minutes, climate_minutes=15,
                       early_minutes=None, completed_actions=()):
    """Decide whether a planned occurrence still permits its pending actions."""
    now = datetime.now(timezone.utc) if now is None else _utc(now)
    if now is None:
        return {"status": "stale_snapshot"}
    if not isinstance(expected, dict) or any(
            not isinstance(expected.get(k), str) or not re.fullmatch(r"[a-f0-9]{64}", expected[k])
            for k in ("key", "revision")):
        return {"status": "invalid_plan"}
    snapshot = calendar_candidates(payload, fetched_at=fetched_at, day=day, timezone_name=timezone_name,
                                   now=now, limit=limit)
    if snapshot["status"] != "ok":
        return {"status": snapshot["status"]}
    key = expected["key"]
    event = next((row for row in snapshot["events"] if row["key"] == key), None)
    if event is None:
        return {"status": snapshot["event_states"].get(key, "missing_or_canceled")}
    if event["revision"] != expected["revision"]:
        return {"status": "event_changed"}
    actions = [action for action, action_key in event["action_keys"].items() if action_key not in completed_actions]
    if not actions:
        return {"status": "already_completed"}
    try:
        timing = trip_timing(event, drive_minutes=drive_minutes, climate_minutes=climate_minutes,
                             early_minutes=early_minutes)
    except (ValueError, OverflowError):
        return {"status": "invalid_route"}
    trigger, departure = _utc(timing["trigger_at"]), _utc(timing["departure_at"])
    detail = dict(event=event, **timing)
    if now < trigger:
        return dict(detail, status="reschedule")
    # Allow late wakeups to still fire anytime before planned departure rather
    # than dropping prep over a short delay past the ideal climate trigger.
    if now >= _utc(event["start"]) or now > departure:
        return dict(detail, status="late")
    return dict(detail, status="ready", actions=actions)
