"""Local vehicle monitoring and scheduling safeguards. Never dispatch commands here."""
from datetime import datetime, timedelta
from hashlib import sha256
import fcntl
import json
import math
import re
from pathlib import Path
from statistics import median


def identity(vehicle_id):
    if not isinstance(vehicle_id, str) or not vehicle_id.strip():
        raise SystemExit("Missing vehicle identity")
    return sha256(vehicle_id.encode()).hexdigest()[:20]


# A sleeping, parked, or offline car stops reporting; its last readings stay usable this long.
DORMANT_LAST_KNOWN_HOURS = 72


def evidence(status, state, now, parse_time, max_minutes):
    """Use measurement times. A current cloud heartbeat alone cannot establish freshness."""
    def stamp(key):
        field = state.get(key) or {}
        return parse_time(field.get("timeStamp", field.get("timestamp"))) if isinstance(field, dict) else None

    def fresh(key):
        at = stamp(key)
        return bool(at and -60 <= (now - at).total_seconds() <= 60 * max_minutes)

    def number(value, minimum, maximum):
        return type(value) in (int, float) and minimum <= value <= maximum

    def recent(key):
        at = stamp(key)
        return bool(at and -60 <= (now - at).total_seconds() <= 3600 * DORMANT_LAST_KNOWN_HOURS)

    loc = state.get("gnssLocation") or {}
    valid_coords = number(loc.get("latitude"), -90, 90) and number(loc.get("longitude"), -180, 180)
    gps = fresh("gnssLocation") and valid_coords
    soc = status.get("battery_soc_pct")
    soc_valid = number(soc, 0, 100)
    current = fresh("batteryLevel") and soc_valid
    gear = str(status.get("gear") or "").lower()
    power = str(status.get("power_state") or "").lower()
    driving = gear in ("drive", "reverse", "neutral") or power in ("go", "drive")
    not_driving = not driving
    parked_fresh = fresh("gearStatus") and gear == "park"
    parked_recent = recent("gearStatus") and gear == "park"
    plug_sources = [k for k in ("chargerState", "chargerStatus") if (state.get(k) or {}).get("value") is not None]
    plug = bool(plug_sources and all(fresh(k) for k in plug_sources) and status["plugged_in"] is not None)
    # Parked, asleep, or offline cars keep their last-known readings. Driving cars with stale data never qualify.
    last_known = bool(not_driving and plug_sources and all(recent(k) for k in plug_sources) and recent("gnssLocation")
                      and valid_coords and status["plugged_in"] is not None
                      and status.get("is_home") is not None)
    battery_recent = recent("batteryLevel") and soc_valid
    ready = ((current and gps and parked_fresh and status.get("online") is not False)
             or (not_driving and parked_recent and battery_recent and recent("gnssLocation") and valid_coords))
    return dict(sample_at=stamp("batteryLevel").isoformat() if (current or (last_known and battery_recent)) else None,
                fresh=current, location_fresh=gps, plug_known=plug, last_known=last_known,
                trip_ready=bool(ready and soc >= 15),
                limit_ready=bool(ready and number(status.get("charge_limit_pct"), 50, 100)))


def observe(status, rows, now):
    """Classify actionable charging evidence without treating scheduled pauses as failures."""
    messages = []
    if status.get("last_known") and not (status["fresh"] and status["location_fresh"] and status["plug_known"]):
        # Parked, asleep, or offline: the last report is trusted up to DORMANT_LAST_KNOWN_HOURS.
        if status["is_home"] and status["plugged_in"] is False:
            messages.append("home and unplugged (last known, vehicle parked or asleep)")
    elif not status["fresh"] or not status["location_fresh"] or status["is_home"] is None or not status["plug_known"]:
        messages.append("incomplete or stale plug, battery or home telemetry")
    elif status["is_home"] and status["plugged_in"] is False:
        messages.append("home and unplugged")
    if status["plug_known"]:
        state = str(status.get("charger_state", "")).lower()
        fields = " ".join(str(status.get(k)) for k in ("charger_state", "charger_status", "charger_derate_status")).lower()
        if re.search(r"(?:^|[ _])(fault(?:ed)?|error|interrupted|failed)(?:$|[ _])", fields):
            messages.append("reported charger fault or interruption")
        if state == "charging_stopped" and rows and rows[-1].get("charging") and status["fresh"]:
            limit = status.get("charge_limit_pct")
            if isinstance(limit, (int, float)) and status["battery_soc_pct"] + 1 < limit:
                at = datetime.fromisoformat(rows[-1]["at"])
                if timedelta(0) < now - at < timedelta(hours=2):
                    messages.append("charging stopped below target, check for scheduled pause")
    return messages


def slow_charging(rows):
    """Compare sustained home charging away from the top-of-charge taper."""
    from vehicle_trends import _charging_sessions
    samples = [(datetime.fromisoformat(row["at"]), row if row.get("is_home") and
                type(row.get("soc")) in (int, float) and row["soc"] < 80
                else dict(row, charging=False)) for row in rows]
    sessions = _charging_sessions(samples)
    if len(sessions) < 5 or sessions[-1]["end"] != samples[-1][0]:
        return False
    rates = [s["stored"] / s["hours"] for s in sessions[-11:]]
    return 0 < rates[-1] < median(rates[:-1]) * 0.5


def update_history(status, directory, load, save, now, record):
    path = directory / ("observations-" + identity(status["id"]) + ".json")
    rows = load(path).get("rows", [])
    status["monitor_findings"] = observe(status, rows, now)
    if status["fresh"] and (not rows or datetime.fromisoformat(status["sample_at"]) > datetime.fromisoformat(rows[-1]["at"])):
        sample = dict(at=status["sample_at"], capacity=status["battery_capacity_kwh"],
                      soc=status["battery_soc_pct"], odometer=status["odometer_miles"],
                      plugged=status["plugged_in"] if status["plug_known"] else None,
                      charging=status["plug_known"] and status["charger_state"] == "charging_active",
                      is_home=status["is_home"] if status["location_fresh"] else None)
        rows = (rows + [sample])[-365:]
        if record:
            save(path, {"rows": rows})
    if status["fresh"] and status["plug_known"] and status["charger_state"] == "charging_active" and slow_charging(rows):
        status["monitor_findings"].append("home charging below half of recent observed speed")
    return rows


def update_fleet(results, directory, load, save):
    """Keep opaque identities only. An empty/partial poll never resets the inventory."""
    current = {identity(s["id"]) for s in results}
    if not current or len(current) != len(results):
        raise SystemExit("Empty or ambiguous fleet inventory")
    path = directory / "fleet.json"
    previous = set(load(path).get("members", current))
    for s in results:
        s["new_vehicle"] = identity(s["id"]) not in previous
        s["missing_vehicle_count"] = len(previous - current)
    save(path, {"members": sorted(current)})


def action_window(directory, vehicle_id, load, save, now, *, review=None, key=None, location=None):
    """Serialize checks and consume short-lived event approvals before dispatch."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / ("actions-" + identity(vehicle_id) + ".json")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = {k: entry for k, entry in load(path).items()
                   if datetime.fromisoformat(entry["at"]) >= now - timedelta(days=30)}
        if review is not None:
            event = review["event"]
            pending = []
            for action in review["actions"]:
                action_key = event["action_keys"][action]
                if entries.get(action_key, {}).get("attempted"):
                    continue
                pending.append(action)
                target = event["location"] if action == "navigation" else ""
                entries[action_key] = dict(at=now.isoformat(), attempted=False,
                                           until=min(now + timedelta(minutes=3),
                                                     datetime.fromisoformat(review["departure_at"])).isoformat(),
                                           target=sha256(target.encode()).hexdigest())
            review["actions"] = pending
            if not pending:
                review["status"] = "already_attempted"
        else:
            receipt = entries.get(key)
            if (not receipt or receipt["attempted"] or datetime.fromisoformat(receipt["until"]) < now
                    or receipt["target"] != sha256((location or "").encode()).hexdigest()):
                raise SystemExit("Trip action expired, mismatched or already attempted. Recheck before proceeding.")
            receipt["attempted"] = True
        save(path, entries)


def calendar_review(args, status, now):
    """Re-read a private, recent calendar export. Do not persist event data."""
    from trip_events import calendar_candidates, revalidate_trigger
    path = Path(args.calendar_file)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 5_000_000:
        raise SystemExit("Invalid calendar snapshot")
    if not args.day or not args.timezone or not args.fetched_at:
        raise SystemExit("Calendar date, timezone and actual fetch time required")
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        raise SystemExit("Cannot parse calendar snapshot")
    context = dict(day=args.day, timezone_name=args.timezone, fetched_at=args.fetched_at,
                   now=now, limit=args.calendar_limit)
    if args.event_key or args.revision:
        if not (args.event_key and args.revision and args.drive_minutes is not None and math.isfinite(args.drive_minutes)):
            raise SystemExit("Revalidation requires key, revision and travel duration")
        return revalidate_trigger(payload, {"key": args.event_key, "revision": args.revision},
                                  drive_minutes=args.drive_minutes, climate_minutes=status["plan"]["climate"]["lead_minutes"],
                                  **context)
    return calendar_candidates(payload, **context)
