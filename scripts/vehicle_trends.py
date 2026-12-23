"""Summarize changes in one vehicle's recorded telemetry without side effects."""

from datetime import datetime, timedelta, timezone
from math import isfinite
from statistics import median


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return observed.astimezone(timezone.utc) if observed.tzinfo else None


def _number(value, low=0, high=float("inf")):
    if type(value) not in (int, float) or not low <= value <= high:
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _parked_rates(samples):
    """Estimate loss when both readings show an unplugged, stationary vehicle."""
    rates = []
    for (start, before), (end, after) in zip(samples, samples[1:]):
        hours = (end - start).total_seconds() / 3600
        if not 1 <= hours <= 72 or before.get("plugged") is not False or after.get("plugged") is not False:
            continue
        odometer = before.get("odometer")
        if not (_number(odometer) and odometer == after.get("odometer")):
            continue
        soc = before.get("soc")
        end_soc = after.get("soc")
        if not (_number(soc, high=100) and _number(end_soc, high=100)) or end_soc > soc:
            continue
        rates.append((end, soc - end_soc, (soc - end_soc) / hours * 24))
    return rates


def _charging_sessions(samples):
    """Group confirmed charging intervals and derive stored energy from SoC gain."""
    sessions = []
    session = None
    for (start, before), (end, after) in zip(samples, samples[1:]):
        hours = (end - start).total_seconds() / 3600
        capacity, end_capacity = before.get("capacity"), after.get("capacity")
        soc, end_soc = before.get("soc"), after.get("soc")
        if (
            not 0 < hours <= 2
            or any(row.get("plugged") is not True or row.get("charging") is not True for row in (before, after))
            or not (_number(soc, high=100) and _number(end_soc, soc, 100))
            or not (_number(capacity, 1, 1000) and _number(end_capacity, capacity * 0.95, capacity * 1.05))
        ):
            if session is not None:
                sessions.append(session)
                session = None
            continue

        if session is None:
            session = {"start": start, "end": start, "hours": 0, "gain": 0, "stored": 0, "input": 0}
        session["end"] = end
        session["hours"] += hours
        session["gain"] += end_soc - soc
        session["stored"] += (end_soc - soc) / 100 * (capacity + end_capacity) / 2
        meter = after.get("input_kwh")
        if session["input"] is not None:
            session["input"] = session["input"] + meter if _number(meter) else None
    if session is not None:
        sessions.append(session)
    return [s for s in sessions if s["hours"] >= 0.25 and s["gain"] >= 1]


def _tire_pressure(samples, alerts):
    by_wheel = {}
    for at, row in samples:
        readings = row.get("psi")
        if not isinstance(readings, dict):
            continue
        for wheel, psi in readings.items():
            if _number(psi, 1, 150):
                by_wheel.setdefault(wheel, []).append((at, psi))

    result = {}
    for wheel, readings in by_wheel.items():
        last, psi = readings[-1]
        # Compare with earlier readings taken on the same dates as the peers.
        prior = [(at, value) for at, value in readings[:-1] if last - at >= timedelta(hours=12)]
        baseline = median(value for _, value in prior) if len(prior) >= 3 else None
        result[wheel] = {
            "latest_psi": psi,
            "last_at": last.isoformat(),
            "baseline_psi": round(baseline, 1) if baseline is not None else None,
            "change_psi": round(psi - baseline, 1) if baseline is not None else None,
            "samples": len(readings),
        }
        if baseline is None or psi - baseline > -4:
            continue

        peer_changes = []
        for other, peer in by_wheel.items():
            peer_by_time = dict(peer)
            if other != wheel and last in peer_by_time:
                simultaneous = [peer_by_time[at] for at, _ in prior if at in peer_by_time]
                if len(simultaneous) >= 3:
                    peer_changes.append(peer_by_time[last] - median(simultaneous))
        if len(peer_changes) >= 2 and psi - baseline <= median(peer_changes) - 3:
            alerts.append(f"{wheel} pressure fell relative to its baseline and other tires")
    return result


def trends(rows):
    """Use telemetry timestamps, qualifying intervals and measured energy only.

    Taking two readings limits what can be inferred about conditions between them.
    Rates and efficiency describe historical samples, with freshness reported by timestamp.
    """
    by_time = {}
    for row in rows:
        at = _timestamp(row.get("at"))
        if at is not None:
            by_time[at] = row
    samples = sorted(by_time.items())
    result = {
        "capacity": None,
        "parked_consumption": None,
        "tire_pressure": {},
        "observed_kw": None,
        "observed_kw_at": None,
        "charging_efficiency_pct": None,
        "alerts": [],
        "limitations": [],
    }
    alerts, limitations = result["alerts"], result["limitations"]
    if not samples:
        limitations.append("No timestamped telemetry available")
        return result

    capacities = [(at, r["capacity"]) for at, r in samples if _number(r.get("capacity"), 1, 1000)]
    if len(capacities) >= 2:
        first, initial = capacities[0]
        last, latest = capacities[-1]
        days = (last - first).total_seconds() / 86400
        result["capacity"] = {
            "earliest_kwh": initial,
            "latest_kwh": latest,
            "change_kwh": round(latest - initial, 2),
            "change_pct": round((latest - initial) / initial * 100, 2),
            "span_days": round(days, 2),
            "samples": len(capacities),
        }
        limitations.append("Reported capacity can vary with calibration and conditions")
    else:
        limitations.append("Capacity change needs at least two reported values")

    rates = _parked_rates(samples)
    if rates:
        ended, loss, latest = rates[-1]
        previous = [rate for _, _, rate in rates[-15:-1]]
        baseline = median(previous) if len(previous) >= 5 else None
        result["parked_consumption"] = {
            "latest_pct_points_per_day": round(latest, 2),
            "baseline_pct_points_per_day": round(baseline, 2) if baseline is not None else None,
            "last_at": ended.isoformat(),
            "intervals": len(rates),
        }
        if baseline is not None and loss >= 2:
            deviation = median(abs(value - baseline) for value in previous)
            if latest > baseline + max(2, 6 * deviation):
                alerts.append("Unplugged battery loss exceeded the parked baseline")
    if len(rates) < 6:
        limitations.append("Parked anomaly detection needs six qualifying unplugged intervals")

    result["tire_pressure"] = _tire_pressure(samples, alerts)
    if not result["tire_pressure"]:
        limitations.append("Tire pressure readings unavailable")

    recent = [
        session for session in _charging_sessions(samples)
        if samples[-1][0] - session["end"] <= timedelta(days=7)
    ]
    if recent:
        session = recent[-1]
        result["observed_kw"] = round(session["stored"] / session["hours"], 2)
        result["observed_kw_at"] = session["end"].isoformat()
        # Require measured supplied energy throughout the same interval.
        efficiency = session["stored"] / session["input"] if session["input"] else None
        if efficiency is not None and efficiency <= 1:
            result["charging_efficiency_pct"] = round(efficiency * 100, 1)
    else:
        limitations.append("Charging rate needs recent contiguous readings with an observable SoC gain")
    if result["charging_efficiency_pct"] is None:
        limitations.append("Efficiency needs valid supplied energy over the same interval")
    return result
