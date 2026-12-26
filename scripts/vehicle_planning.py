"""Estimate Rivian trip readiness from one vehicle's observations.

Pass total expected driving miles, including return and intermediate legs. Zero
represents a confirmed empty physical-trip calendar. An unresolved leg means
the total remains unknown. The planner returns recommendations only.
"""

from datetime import datetime, timedelta, timezone
from math import ceil, isfinite
from statistics import median
from zoneinfo import ZoneInfo

from vehicle_trends import trends


TIERS = (70, 85, 100)
RESERVE_PCT = 15
MAX_TELEMETRY_AGE = timedelta(minutes=15)
DORMANT_TELEMETRY_AGE = timedelta(hours=72)
HISTORY_WINDOW = timedelta(days=45)


# Normalize timestamps and numeric evidence before doing arithmetic.
def _time(value):
    try:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc) if value.utcoffset() is not None else None
        if isinstance(value, str) and not value.isdigit():
            return _time(datetime.fromisoformat(value.replace("Z", "+00:00")))
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            numeric = float(value)
            return datetime.fromtimestamp(numeric / 1000 if numeric > 1e11 else numeric, timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _number(value, minimum, maximum):
    return type(value) in (int, float) and minimum <= value <= maximum and isfinite(value)


def _history(rows, now):
    observed = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        at = _time(row.get("at"))
        if at is not None and timedelta() <= now - at <= HISTORY_WINDOW:
            observed[at] = {**row, "at": at.isoformat()}
    return sorted(observed.items())


def _driving_baseline(samples, zone):
    """Estimate driving demand using plausible unplugged intervals and daily mileage."""
    rates = []
    daily = {}
    unplanned = {}
    for at, row in samples:
        if _number(row.get("unplanned_miles"), 0, 600):
            unplanned[at.astimezone(zone).date()] = row["unplanned_miles"]
    # Daily comparisons use the last reading each day. More frequent same-day
    # recording should not make the daily sample disappear.
    last_by_day = {at.astimezone(zone).date(): (at, row) for at, row in samples}
    daily_pairs = list(last_by_day.values())
    for (start, before), (end, after) in zip(daily_pairs, daily_pairs[1:]):
        hours = (end - start).total_seconds() / 3600
        first, last = before.get("odometer"), after.get("odometer")
        if 20 <= hours <= 28 and _number(first, 0, 1_000_000) and _number(last, first, first + 600):
            daily[end.astimezone(zone).date()] = (last - first) * 24 / hours

    for (start, before), (end, after) in zip(samples, samples[1:]):
        hours = (end - start).total_seconds() / 3600
        if not 0.1 <= hours <= 26 or not all(row.get("plugged") is False for row in (before, after)):
            continue
        old_odometer, new_odometer = before.get("odometer"), after.get("odometer")
        old_soc, new_soc = before.get("soc"), after.get("soc")
        old_capacity, new_capacity = before.get("capacity"), after.get("capacity")
        if not (
            _number(old_odometer, 0, 1_000_000)
            and _number(new_odometer, old_odometer + 5, old_odometer + min(600, hours * 100))
            and _number(old_soc, 1, 100)
            and _number(new_soc, 0, old_soc - 1)
            and _number(old_capacity, 1, 1000)
            and _number(new_capacity, old_capacity * 0.95, old_capacity * 1.05)
        ):
            continue
        stored_kwh = (old_soc - new_soc) / 100 * (old_capacity + new_capacity) / 2
        rate = stored_kwh / (new_odometer - old_odometer)
        if 0.1 <= rate <= 2:
            rates.append(rate)

    # Use an upper-quartile trip rate so a handful of efficient trips do not
    # erase the observed cost of less efficient driving.
    typical = median(daily.values()) if len(daily) >= 5 else None
    typical_unplanned = median(unplanned.values()) if len(unplanned) >= 5 else None
    return {
        "kwh_per_mile": sorted(rates)[ceil(len(rates) * 0.75) - 1] if len(rates) >= 3 else None,
        "driving_samples": len(rates),
        "typical_daily_miles": typical,
        "daily_samples": len(daily),
        "typical_unplanned_miles": typical_unplanned,
        "unplanned_samples": len(unplanned),
    }


def _range_at_full(status, baseline, fresh, cold, forecast):
    """Use the more conservative available range estimate and allow for weather."""
    estimates = {}
    if fresh:
        soc, dte = status.get("battery_soc_pct"), status.get("range_miles")
        if _number(soc, 15, 100) and _number(dte, 1, 1000) and dte * 100 / soc <= 1000:
            estimates["displayed_range"] = dte * 100 / soc
        rate = baseline["kwh_per_mile"]
        capacity = status.get("battery_capacity_kwh")
        if rate is not None and _number(capacity, 1, 1000):
            estimates["observed_driving"] = min(1000, capacity / rate)
    if forecast is None:
        reduction = 0.15 if cold else 0.0
    else:
        reduction = max(0, min(0.25, (45 - forecast) / 200), min(0.12, (forecast - 90) / 120))
    full = min(estimates.values()) * (1 - reduction) if estimates else None
    return full, list(estimates), reduction


def _charging_timeline(status, samples, now, departure, window, target, fresh):
    result = {
        "basis": "refresh vehicle telemetry",
        "continuous_minutes_required": None,
        "available_minutes": None,
        "ready_by_departure": None,
        "net_kw": None,
    }
    if departure is not None:
        time_left = max(0, (departure - now).total_seconds() / 60)
        window = min(window, time_left) if window is not None else None
    result["available_minutes"] = round(window, 1) if window is not None else None
    if not fresh or target is None:
        return result if not fresh else dict(result, basis="trip target unavailable")
    soc, plugged = status.get("battery_soc_pct"), status.get("plugged_in")
    if not _number(soc, 0, 100):
        return dict(result, basis="charge level unavailable")
    if soc >= target:
        return dict(result, basis="target already reached", continuous_minutes_required=0,
                    ready_by_departure=True if departure is not None else None)
    if plugged is not True:
        return dict(result, basis="vehicle unplugged" if plugged is False else "plug status unknown",
                    ready_by_departure=False if window == 0 and departure is not None else None)

    charging = status.get("charger_state") == "charging_active"
    eta = status.get("time_to_end_of_charge_min")
    if charging and target == status.get("charge_limit_pct") and _number(eta, 0.01, 60 * 48):
        minutes, basis = ceil(eta), "vehicle ETA for current target"
    else:
        # Match home observations with a known home location. Away from home,
        # only consider a recent, contiguous session that still appears active.
        current_session = now - timedelta(minutes=30)
        if status.get("is_home") is True:
            comparable = [row if row.get("is_home") is True else {**row, "charging": False}
                          for _, row in samples]
        elif charging:
            comparable = [row for at, row in samples if at >= current_session]
        else:
            comparable = []
        observed = trends(comparable)
        rate, at = observed["observed_kw"], _time(observed["observed_kw_at"])
        max_age = timedelta(days=7) if status.get("is_home") is True else timedelta(minutes=15)
        capacity = status.get("battery_capacity_kwh")
        if at is None or now - at > max_age or not _number(rate, 0.5, 350) or not _number(capacity, 1, 1000):
            return dict(result, basis="no comparable confirmed charging rate",
                        ready_by_departure=False if window == 0 and departure is not None else None)
        # A high-power charging rate below 80% does not predict the rate
        # above 80%. Treat the estimate as a lower bound unless we have an ETA.
        minutes = ceil((target - soc) / 100 * capacity / rate * 60)
        basis = "observed net charging rate"
        result["net_kw"] = rate
        if rate > 20 and target > 80:
            result["duration_is_lower_bound"] = True
            basis = "observed net charging rate before possible taper"
    ready = None
    if departure is not None:
        time_left = max(0, (departure - now).total_seconds() / 60)
        if minutes > time_left:
            ready = False
        elif window is not None and minutes > window:
            ready = False
        elif window is not None and not result.get("duration_is_lower_bound"):
            ready = True
    return dict(result, basis=basis, continuous_minutes_required=minutes, ready_by_departure=ready)


def _climate(status, now, departure, forecast, fresh):
    target = 69
    cabin = status.get("cabin_temp_f") if fresh else None
    differences = [abs(value - target) for value in (cabin, forecast) if _number(value, -80, 170)]
    if differences:
        delta = max(differences)
        lead = 5 if delta <= 12 else 10 if delta <= 30 else 15 if delta <= 55 else 20
    else:
        lead = 10
    start = max(now, departure - timedelta(minutes=lead)) if departure and departure >= now else None
    return {"lead_minutes": lead, "target_f": target, "start_at": start.isoformat() if start else None}


def plan(status, rows, now, *, miles=None, departure=None, forecast_f=None, available_minutes=None):
    """Suggest a charge tier, readiness estimate and cabin-preparation lead time.

    Optional observation fields are is_home for comparable charging samples and
    unplanned_miles for a completed day with known unscheduled driving. An
    available charging window should reflect the existing schedule. Without
    that input, the result can identify insufficient time or state uncertainty.
    """
    now = _time(now)
    if now is None:
        raise ValueError("Provide a timestamp with a UTC offset")
    departure = _time(departure)
    zone = ZoneInfo("America/Chicago")
    season = (departure or now).astimezone(zone).month
    forecast = forecast_f if _number(forecast_f, -80, 140) else None
    cold = forecast < 45 if forecast is not None else season in {11, 12, 1, 2, 3}
    window = float(available_minutes) if _number(available_minutes, 0, 1_000_000) else None
    stamp = _time(status.get("sample_at") or status.get("last_sync"))
    fresh = stamp is not None and -timedelta(minutes=1) <= now - stamp <= MAX_TELEMETRY_AGE
    usable = fresh or bool(
        status.get("last_known") and stamp is not None and -timedelta(minutes=1) <= now - stamp <= DORMANT_TELEMETRY_AGE
    )
    samples = _history(rows, now)
    baseline = _driving_baseline(samples, zone)
    full_range, range_sources, reduction = _range_at_full(status, baseline, usable, cold, forecast)
    trip_miles = float(miles) if _number(miles, 0, 10_000) else None
    extra = baseline["typical_unplanned_miles"]
    if extra is None:
        # Typical total driving gives limited evidence for unscheduled mileage.
        # Use only the portion that exceeds the expected itinerary.
        daily = baseline["typical_daily_miles"]
        extra = max(0, daily - trip_miles) if daily is not None and trip_miles is not None else 0
    planned = trip_miles + extra if trip_miles is not None else None

    range_by_tier = {tier: full_range * (tier - RESERVE_PCT) / 100 for tier in TIERS} if full_range else {}
    bands = (60, 145) if cold else (80, 175)
    if range_by_tier:
        # The routine tier leaves more flexibility for unexpected errands.
        bands = (0.7 * range_by_tier[70], range_by_tier[85])
    if trip_miles is None:
        target, basis = None, "complete trip mileage unavailable"
    elif trip_miles == 0:
        target, basis = 70, "no scheduled physical trips"
    else:
        target = 70 if planned < bands[0] else 85 if planned <= bands[1] else 100
        basis = "usable range with reserve" if range_by_tier else "seasonal fallback"

    limit = status.get("charge_limit_pct")
    suggestion = None
    if usable and _number(limit, 0, 100):
        if target == 70 and trip_miles == 0 and limit > 70:
            suggestion = 70
        elif target in (85, 100) and target > limit:
            suggestion = target

    return {
        "telemetry_fresh": fresh,
        "telemetry_usable": usable,
        "target_pct": target,
        "target_basis": basis,
        "charge_limit_suggestion_pct": suggestion,
        "trip_miles": trip_miles,
        "estimated_total_miles": round(planned, 1) if planned is not None else None,
        "driving_baseline": {key: round(value, 3) if isinstance(value, float) else value
                             for key, value in baseline.items()},
        "range_sources": range_sources,
        "weather_reduction_pct": round(reduction * 100, 1),
        "usable_miles_by_tier": {str(tier): round(usable, 1) for tier, usable in range_by_tier.items()},
        "within_target_range": planned <= range_by_tier[target] if target in range_by_tier else None,
        "charging": _charging_timeline(status, samples, now, departure, window, target, usable),
        "climate": _climate(status, now, departure, forecast, usable),
    }
