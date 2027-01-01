#!/usr/bin/env python3
"""Rivian multi-vehicle monitoring and control CLI.

Uses `rivian-python-client` to authenticate against the Rivian GraphQL API,
monitor state of charge / charging / cabin climate across multiple Rivians,
and execute signed vehicle commands (charging control, charge limits, cabin
pre-conditioning, wake, navigation destinations, and departure schedules).

Credentials and enrolled phone keys are stored under `~/.config/rivian/` with
0600 permissions and are never printed to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import logging
import re
import json
import math
import os
import stat
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from collections.abc import Awaitable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any

import aiohttp
import vehicle_monitor
from rivian import Rivian, parallax
from rivian.const import VehicleCommand, VEHICLE_STATE_PROPERTIES, VEHICLE_STATES_SUBSCRIPTION_ONLY_PROPERTIES
from rivian.exceptions import (
    RivianApiException,
    RivianApiRateLimitError,
    RivianBadRequestError,
    RivianInvalidCredentials,
    RivianInvalidOTP,
    RivianTemporarilyLockedError,
    RivianUnauthenticated,
)
from rivian.utils import generate_key_pair

# ---------------------------------------------------------------------------
# Configuration, Storage Paths & Telemetry Property Sets
# ---------------------------------------------------------------------------

HTTP_TIMEOUT = aiohttp.ClientTimeout(total=25, connect=10, sock_read=20)
NON_RETRYABLE_RIVIAN_ERRORS = (
    RivianUnauthenticated,
    RivianInvalidCredentials,
    RivianInvalidOTP,
    RivianBadRequestError,
    RivianApiRateLimitError,
    RivianTemporarilyLockedError,
)

CONFIG_DIR = Path(os.environ.get("RIVIAN_CONFIG_DIR", Path.home() / ".config" / "rivian"))
SESSION_FILE = CONFIG_DIR / "session.json"
KEYS_FILE = CONFIG_DIR / "keys.json"
ALIASES_FILE = CONFIG_DIR / "aliases.json"
HOME_FILE = CONFIG_DIR / "home.json"
BATTERY_HEALTH_LOG_FILE = CONFIG_DIR / "battery_health_history.jsonl"

STATUS_PROPERTIES: set[str] = {
    "cloudConnection",
    "gnssLocation",
    "powerState",
    "gearStatus",
    "driveMode",
    "batteryLevel",
    "batteryLimit",
    "batteryCapacity",
    "distanceToEmpty",
    "chargerState",
    "chargerStatus",
    "chargePortState",
    "chargingDisabledAll",
    "chargerDerateStatus",
    "remoteChargingAvailable",
    "timeToEndOfCharge",
    "cabinClimateInteriorTemperature",
    "cabinClimateDriverTemperature",
    "cabinPreconditioningStatus",
    "cabinPreconditioningType",
    "defrostDefogStatus",
    "petModeStatus",
    "seatFrontLeftHeat",
    "seatFrontRightHeat",
    "seatFrontLeftVent",
    "seatFrontRightVent",
    "steeringWheelHeat",
    "doorFrontLeftLocked",
    "doorFrontRightLocked",
    "doorRearLeftLocked",
    "doorRearRightLocked",
    "doorFrontLeftClosed",
    "doorFrontRightClosed",
    "doorRearLeftClosed",
    "doorRearRightClosed",
    "closureFrunkClosed",
    "closureLiftgateClosed",
    "closureTailgateClosed",
    "vehicleMileage",
    "twelveVoltBatteryHealth",
    "otaCurrentVersion",
    "otaAvailableVersion",
}

HEALTH_PROPERTIES: set[str] = {
    "cloudConnection",
    "batteryLevel",
    "batteryCapacity",
    "batteryCellType",
    "batteryHvThermalEvent",
    "batteryHvThermalEventPropagation",
    "batteryNeedsLfpCalibration",
    "twelveVoltBatteryHealth",
    "limitedRegenCold",
    "limitedAccelCold",
    "chargerDerateStatus",
    "brakeFluidLow",
    "wiperFluidState",
    "btmFfHardwareFailureStatus",
    "btmIcHardwareFailureStatus",
    "btmLfdHardwareFailureStatus",
    "btmOcHardwareFailureStatus",
    "btmRfHardwareFailureStatus",
    "btmRfdHardwareFailureStatus",
    "tirePressureStatusFrontLeft",
    "tirePressureStatusFrontRight",
    "tirePressureStatusRearLeft",
    "tirePressureStatusRearRight",
    "windowFrontLeftCalibrated",
    "windowFrontRightCalibrated",
    "windowRearLeftCalibrated",
    "windowRearRightCalibrated",
    "windowFrontLeftClosed",
    "windowFrontRightClosed",
    "windowRearLeftClosed",
    "windowRearRightClosed",
    "doorFrontLeftClosed",
    "doorFrontRightClosed",
    "doorRearLeftClosed",
    "doorRearRightClosed",
    "doorFrontLeftLocked",
    "doorFrontRightLocked",
    "doorRearLeftLocked",
    "doorRearRightLocked",
    "closureFrunkClosed",
    "closureLiftgateClosed",
    "closureTailgateClosed",
    "closureTonneauClosed",
    "alarmSoundStatus",
    "serviceMode",
    "vehicleMileage",
    "otaCurrentVersion",
    "otaAvailableVersion",
    "otaCurrentStatus",
}

TIRE_PSI_SUBSCRIPTION_PROPERTIES: set[str] = {
    "tirePressureFrontLeft",
    "tirePressureFrontRight",
    "tirePressureRearLeft",
    "tirePressureRearRight",
}

BAR_TO_PSI = 14.5037738
KM_TO_MILES = 0.621371
M_TO_MILES = 0.000621371


def _ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Error: Failed to parse {path}: {exc}") from exc


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write sensitive JSON config/state with 0600 permissions before writing bytes."""
    _ensure_config_dir()
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    # Use a unique temp file in the target directory so concurrent runs cannot collide,
    # and tighten permissions on the file descriptor before writing secrets.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_session() -> dict[str, Any]:
    return _read_json(SESSION_FILE)


def _save_session(data: dict[str, Any]) -> None:
    _write_json(SESSION_FILE, data)


def _load_keys() -> dict[str, Any]:
    return _read_json(KEYS_FILE)


def _save_keys(data: dict[str, Any]) -> None:
    _write_json(KEYS_FILE, data)


def _load_aliases() -> dict[str, str]:
    raw = _read_json(ALIASES_FILE)
    return {str(k).lower(): str(v) for k, v in raw.items()}


def _save_aliases(data: dict[str, str]) -> None:
    _write_json(ALIASES_FILE, data)


def _load_home() -> dict[str, Any]:
    return _read_json(HOME_FILE)


def _save_home(data: dict[str, Any]) -> None:
    _write_json(HOME_FILE, data)


def _haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _is_plugged_in(charger_state: Any, charger_status: Any) -> bool | None:
    if charger_status in {"chrgr_sts_not_connected", "not_connected"} and charger_state in {
            "charging_active", "charging_complete", "charging_stopped", "charging_connecting"}:
        return None
    if isinstance(charger_status, str) and charger_status.startswith("chrgr_sts_connected"):
        return True
    if charger_state in {"charging_active", "charging_complete", "charging_stopped", "charging_connecting"}:
        return True
    if charger_state == "charging_ready" or charger_status in {"chrgr_sts_not_connected", "not_connected"}:
        return False
    return None


def _c_to_f(c: float) -> float:
    return (c * 9.0 / 5.0) + 32.0


def _f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0


def _fmt_temp(celsius: float | None, unit: str = "f") -> str:
    if celsius is None:
        return "n/a"
    if unit == "c":
        return f"{celsius:.1f}°C"
    if unit == "both":
        return f"{_c_to_f(celsius):.1f}°F ({celsius:.1f}°C)"
    return f"{_c_to_f(celsius):.1f}°F"


def _parse_target_temp_c(raw: str, unit: str) -> float:
    val_upper = raw.strip().upper()
    if val_upper == "LO":
        return 0.0
    if val_upper == "HI":
        return 63.5
    try:
        numeric = float(raw)
    except ValueError as exc:
        raise SystemExit(
            f"Error: Invalid temperature '{raw}'. Use a number (e.g. 70 for °F or 21 for °C), LO, or HI."
        ) from exc
    celsius = _f_to_c(numeric) if unit == "f" else numeric
    # Rivian accepts 16..29°C in 0.5°C increments (or 0 / 63.5 for LO / HI).
    celsius_rounded = round(celsius * 2.0) / 2.0
    if not (16.0 <= celsius_rounded <= 29.0):
        raise SystemExit(
            f"Error: Target temperature {raw}°{unit.upper()} ({celsius_rounded:.1f}°C) is out of Rivian's allowed range "
            "(61°F–84°F / 16°C–29°C, or LO/HI)."
        )
    return celsius_rounded


def _fmt_duration_minutes(minutes: int | float | None) -> str:
    if minutes is None:
        return "n/a"
    mins = int(round(minutes))
    if mins <= 0:
        return "0m"
    hours, rem = divmod(mins, 60)
    if hours and rem:
        return f"{hours}h {rem}m"
    if hours:
        return f"{hours}h"
    return f"{rem}m"


def _val(state: dict[str, Any], key: str) -> Any:
    entry = state.get(key)
    if isinstance(entry, dict) and "value" in entry:
        return entry["value"]
    return entry


# ---------------------------------------------------------------------------
# Client Construction, Transient Read Retries & Vehicle Resolution
# ---------------------------------------------------------------------------


def _build_rivian_client(**kwargs: Any) -> Rivian:
    """Create a Rivian client backed by an owned aiohttp session with bounded total/socket timeouts."""
    http_session = aiohttp.ClientSession(timeout=HTTP_TIMEOUT)
    client = Rivian(request_timeout=20, session=http_session, **kwargs)
    # Mark owned so `await client.close()` closes the aiohttp session cleanly.
    client._close_session = True
    return client


async def _retry_read(fn: Any, *, attempts: int = 2, delay: float = 2.0) -> Any:
    """Retry idempotent Rivian read calls once on transient network/API glitches (e.g. post-sleep)."""
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except NON_RETRYABLE_RIVIAN_ERRORS:
            raise
        except (RivianApiException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt >= attempts:
                raise
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _make_client(session: dict[str, Any], *, require_auth: bool = True) -> Rivian:
    """Build an authenticated Rivian client from saved session tokens."""
    if require_auth and not session.get("user_session_token"):
        raise SystemExit(
            "Error: Not logged in. Run `login --email <your-rivian-email>` first."
        )
    return _build_rivian_client(
        access_token=session.get("access_token") or "",
        refresh_token=session.get("refresh_token") or "",
        csrf_token=session.get("csrf_token") or "",
        app_session_token=session.get("app_session_token") or "",
        user_session_token=session.get("user_session_token") or "",
    )


async def _fetch_user_info(client: Rivian, *, include_phones: bool = True) -> dict[str, Any]:
    """Fetch current Rivian user and vehicle list with a single transient retry."""
    async def _do() -> dict[str, Any]:
        resp = await client.get_user_information(include_phones=include_phones)
        return await resp.json()

    data = await _retry_read(_do)
    current_user = (data.get("data") or {}).get("currentUser")
    if not current_user:
        raise SystemExit("Error: Unable to retrieve Rivian user information. Session may have expired; re-run `login`.")
    return current_user


def _extract_vehicles(user_info: dict[str, Any]) -> list[dict[str, Any]]:
    vehicles: list[dict[str, Any]] = []
    for item in user_info.get("vehicles") or []:
        veh = item.get("vehicle") or {}
        vas = item.get("vas") or {}
        vstate = veh.get("vehicleState") or {}
        supported = {
            f.get("name"): f.get("status")
            for f in (vstate.get("supportedFeatures") or [])
            if f.get("name")
        }
        vehicles.append(
            {
                "id": item.get("id") or veh.get("id"),
                "vin": item.get("vin") or veh.get("vin"),
                "name": item.get("name") or f"{veh.get('modelYear', '')} {veh.get('model', 'Rivian')}".strip(),
                "model": veh.get("model") or "Unknown",
                "model_year": veh.get("modelYear"),
                "make": veh.get("make") or "Rivian",
                "state": item.get("state"),
                "roles": item.get("roles") or [],
                "vas_vehicle_id": vas.get("vasVehicleId"),
                "vehicle_public_key": vas.get("vehiclePublicKey"),
                "supported_features": supported,
            }
        )
    return vehicles


def _resolve_vehicle(
    vehicles: list[dict[str, Any]],
    query: str,
    aliases: dict[str, str],
) -> dict[str, Any]:
    if not vehicles:
        raise SystemExit("Error: No vehicles found on this Rivian account.")
    q = query.strip().lower()
    if q in aliases:
        target_id = aliases[q].lower()
        for v in vehicles:
            if (v["id"] or "").lower() == target_id or (v["vin"] or "").lower() == target_id:
                return v

    # Exact match on id, vin, name, or model
    exact = [
        v
        for v in vehicles
        if q in {
            (v["id"] or "").lower(),
            (v["vin"] or "").lower(),
            (v["name"] or "").lower(),
            (v["model"] or "").lower(),
        }
    ]
    if len(exact) == 1:
        return exact[0]

    # Substring match on name, model, vin, or id
    partial = [
        v
        for v in vehicles
        if q in (v["name"] or "").lower()
        or q in (v["model"] or "").lower()
        or q in (v["vin"] or "").lower()
        or q in (v["id"] or "").lower()
    ]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(f"{v['name']} ({v['model']}, VIN ...{(v['vin'] or '')[-6:]})" for v in partial)
        raise SystemExit(
            f"Error: Ambiguous vehicle '{query}'. Matches: {names}. "
            "Specify a more specific name, VIN suffix, vehicle ID, or configure an alias with `alias set`."
        )
    available = ", ".join(f"{v['name']} ({v['model']}, VIN ...{(v['vin'] or '')[-6:]})" for v in vehicles)
    raise SystemExit(f"Error: No vehicle matching '{query}'. Available vehicles: {available}")


def _find_matching_enrolled_phone(
    user_info: dict[str, Any], vehicle_id: str, public_key: str
) -> dict[str, str] | None:
    for phone in user_info.get("enrolledPhones") or []:
        vas = phone.get("vas") or {}
        if vas.get("publicKey") != public_key:
            continue
        for enrolled in phone.get("enrolled") or []:
            if enrolled.get("vehicleId") == vehicle_id:
                return {
                    "vas_phone_id": vas.get("vasPhoneId") or "",
                    "identity_id": enrolled.get("identityId") or "",
                    "device_name": enrolled.get("deviceName") or "",
                }
    return None


def _get_vehicle_key_record(
    vehicle: dict[str, Any], user_info: dict[str, Any]
) -> dict[str, Any]:
    keys = _load_keys()
    vid = vehicle["id"]
    rec = keys.get(vid)
    if not rec:
        raise SystemExit(
            f"Error: No enrolled phone key found for '{vehicle['name']}' ({vid}).\n"
            f"Run `enroll-key \"{vehicle['name']}\" --confirm` first (and `pair-ble` if your vehicle requires one-time BLE pairing)."
        )
    # Refresh vas_vehicle_id / vehicle_public_key / identity_id if available from user_info
    changed = False
    if vehicle.get("vas_vehicle_id") and rec.get("vas_vehicle_id") != vehicle["vas_vehicle_id"]:
        rec["vas_vehicle_id"] = vehicle["vas_vehicle_id"]
        changed = True
    if vehicle.get("vehicle_public_key") and rec.get("vehicle_public_key") != vehicle["vehicle_public_key"]:
        rec["vehicle_public_key"] = vehicle["vehicle_public_key"]
        changed = True
    if (not rec.get("vas_phone_id") or not rec.get("identity_id")) and rec.get("public_key"):
        matched = _find_matching_enrolled_phone(user_info, vid, rec["public_key"])
        if matched:
            rec.update(matched)
            changed = True
    if changed:
        keys[vid] = rec
        _save_keys(keys)

    missing = [k for k in ("private_key", "vehicle_public_key", "identity_id", "vas_phone_id") if not rec.get(k)]
    if missing:
        raise SystemExit(
            f"Error: Key record for '{vehicle['name']}' is missing fields: {', '.join(missing)}. "
            "Re-run `enroll-key` to re-register."
        )
    return rec


async def _dispatch_vehicle_command(
    client: Rivian,
    vehicle: dict[str, Any],
    key_rec: dict[str, Any],
    command: VehicleCommand,
    params: dict[str, Any] | None = None,
    *,
    transport: str = "auto",
    wait: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    Rivian.validate_vehicle_command(command, params)

    feature = parallax.vehicle_command_feature(command)
    supports_parallax = bool(feature and vehicle["supported_features"].get(feature) == "AVAILABLE")

    if transport == "parallax":
        use_parallax = True
    elif transport == "legacy":
        use_parallax = False
    else:
        use_parallax = supports_parallax

    if use_parallax and feature is None:
        use_parallax = False

    if use_parallax:
        rvm, payload = parallax.encode_vehicle_command(
            command, params, model=vehicle.get("model")
        )
        command_id = str(uuid.uuid4())
        final_state: dict[str, Any] | None = None
        done_event = asyncio.Event()
        unsubscribe = None

        if wait:
            def _on_state(data: dict[str, Any]) -> None:
                nonlocal final_state
                decoded = parallax.decode_command_state_message(data)
                if decoded:
                    final_state = decoded
                    if decoded.get("progress") == "complete":
                        done_event.set()

            unsubscribe = await client.subscribe_for_parallax_command_state(
                vehicle["id"], command_id, _on_state
            )

        try:
            sent_id = await client.send_parallax_command(
                vehicle["id"],
                rvm,
                payload,
                identity_id=key_rec["identity_id"],
                vehicle_key=key_rec["vehicle_public_key"],
                private_key=key_rec["private_key"],
                command_id=command_id,
            )
            if not sent_id:
                raise SystemExit(f"Error: Rivian API did not accept Parallax command {command} ({rvm}).")

            if wait and unsubscribe:
                try:
                    await asyncio.wait_for(done_event.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    final_state = final_state or {"progress": "timeout", "status": "unknown"}
        finally:
            if unsubscribe:
                await unsubscribe()

        return {
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "command": str(command),
            "params": params or {},
            "transport": "parallax",
            "rvm": rvm,
            "command_id": sent_id,
            "result": final_state,
        }

    # Legacy sendVehicleCommand
    command_id = await client.send_vehicle_command(
        command,
        vehicle_id=vehicle["id"],
        phone_id=key_rec["vas_phone_id"],
        identity_id=key_rec["identity_id"],
        vehicle_key=key_rec["vehicle_public_key"],
        private_key=key_rec["private_key"],
        params=params,
    )
    if not command_id:
        raise SystemExit(f"Error: Rivian API did not accept legacy command {command}.")

    final_state = None
    if wait:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            resp = await client.get_vehicle_command_state(command_id)
            data = await resp.json()
            cmd_state = (data.get("data") or {}).get("getVehicleCommand") or {}
            final_state = cmd_state
            state_str = str(cmd_state.get("state") or "").upper()
            if state_str in {"PROCESSED", "COMPLETED", "FAILED", "TIMED_OUT", "ERROR"}:
                break
            await asyncio.sleep(2.0)

    return {
        "vehicle": vehicle["name"],
        "vehicle_id": vehicle["id"],
        "command": str(command),
        "params": params or {},
        "transport": "legacy",
        "command_id": command_id,
        "result": final_state,
    }


def _check_wait_result(res: dict[str, Any]) -> str | None:
    """Return an error summary if a waited vehicle command timed out or failed."""
    result = res.get("result")
    cmd = res.get("command", "command")
    if not isinstance(result, dict):
        return f"Rivian command {cmd} confirmation unavailable (no result returned)."
    if res.get("transport") == "parallax":
        progress = str(result.get("progress") or "").lower()
        status = str(result.get("status") or "").lower()
        error = result.get("error")
        # Parallax decodes RESPONSE_STATUS_TIMEOUT/UNDEFINED/missing as "timeout"/"undefined"/"";
        # require an explicit success status instead of a denylist.
        if progress != "complete" or status not in {"success", "ok"} or error:
            detail = f"progress={progress or 'unknown'}, status={status or 'unknown'}"
            if error:
                detail += f", error={error}"
            return f"Rivian Parallax command {cmd} did not complete cleanly ({detail})."
        return None
    state = str(result.get("state") or "").upper()
    if state not in {"PROCESSED", "COMPLETED"}:
        return f"Rivian legacy command {cmd} did not complete cleanly (state={state or 'unknown'})."
    return None


def _require_confirm(args: argparse.Namespace, preview: dict[str, Any]) -> bool:
    if getattr(args, "dry_run", False) or not getattr(args, "confirm", False):
        print("DRY RUN (no command sent). Pass --confirm to execute:")
        print(json.dumps(preview, indent=2))
        return False
    return True


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

async def cmd_login(args: argparse.Namespace) -> None:
    email = args.email.strip()
    if args.password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    elif args.password:
        password = args.password
    else:
        password = getpass.getpass(f"Rivian password for {email}: ")

    if not password:
        raise SystemExit("Error: Empty password.")

    client = _build_rivian_client()
    try:
        await client.create_csrf_token()
        await client.authenticate(email, password)
        if client._otp_needed:
            _save_session(
                {
                    "username": email,
                    "csrf_token": client._csrf_token,
                    "app_session_token": client._app_session_token,
                    "otp_token": client._otp_token,
                    "otp_pending": True,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            print("MFA / OTP required. Check your Rivian SMS/authenticator code and run:")
            print(f"  {sys.argv[0]} verify-otp <6-digit-code>")
            return

        session = {
            "username": email,
            "csrf_token": client._csrf_token or "",
            "app_session_token": client._app_session_token or "",
            "user_session_token": client._user_session_token or "",
            "access_token": client._access_token or "",
            "refresh_token": client._refresh_token or "",
            "otp_pending": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        user_info = await _fetch_user_info(client, include_phones=True)
        session["user_id"] = user_info.get("id")
        _save_session(session)
        vehicles = _extract_vehicles(user_info)
        print(f"Login successful for {email}. Session saved to {SESSION_FILE} (chmod 600).")
        print(f"Discovered {len(vehicles)} vehicle(s):")
        for v in vehicles:
            print(f"  - {v['name']} ({v['model_year']} {v['model']}, VIN: {v['vin']}, ID: {v['id']})")
    except RivianInvalidCredentials as exc:
        raise SystemExit(f"Error: Invalid Rivian email or password: {exc}") from exc
    finally:
        await client.close()


async def cmd_verify_otp(args: argparse.Namespace) -> None:
    session = _load_session()
    if not session.get("otp_pending") or not session.get("otp_token"):
        raise SystemExit("Error: No pending OTP login found. Run `login --email <email>` first.")

    client = _build_rivian_client(
        csrf_token=session.get("csrf_token", ""),
        app_session_token=session.get("app_session_token", ""),
    )
    client._otp_needed = True
    client._otp_token = session["otp_token"]
    try:
        await client.validate_otp(session["username"], args.code.strip())
        new_session = {
            "username": session["username"],
            "csrf_token": client._csrf_token or "",
            "app_session_token": client._app_session_token or "",
            "user_session_token": client._user_session_token or "",
            "access_token": client._access_token or "",
            "refresh_token": client._refresh_token or "",
            "otp_pending": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        user_info = await _fetch_user_info(client, include_phones=True)
        new_session["user_id"] = user_info.get("id")
        _save_session(new_session)
        vehicles = _extract_vehicles(user_info)
        print(f"OTP verified for {session['username']}. Session saved to {SESSION_FILE} (chmod 600).")
        print(f"Discovered {len(vehicles)} vehicle(s):")
        for v in vehicles:
            print(f"  - {v['name']} ({v['model_year']} {v['model']}, VIN: {v['vin']}, ID: {v['id']})")
    except RivianInvalidOTP as exc:
        raise SystemExit(f"Error: Invalid OTP code: {exc}") from exc
    finally:
        await client.close()


async def cmd_check(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    keys = _load_keys()
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicles = _extract_vehicles(user_info)
        if args.json:
            payload = {
                "authenticated": True,
                "username": session.get("username"),
                "user_id": user_info.get("id"),
                "vehicle_count": len(vehicles),
                "vehicles": [
                    {
                        "id": v["id"],
                        "vin": v["vin"],
                        "name": v["name"],
                        "model": v["model"],
                        "model_year": v["model_year"],
                        "key_enrolled": v["id"] in keys,
                        "ble_paired": bool((keys.get(v["id"]) or {}).get("ble_paired")),
                        "parallax_charging": v["supported_features"].get("PVS_ENRG_CMD"),
                        "parallax_comfort": v["supported_features"].get("PVS_COMF_CMD"),
                        "aliases": [a for a, target in aliases.items() if target == v["id"]],
                    }
                    for v in vehicles
                ],
            }
            print(json.dumps(payload, indent=2))
            return

        print(f"Rivian API connection OK (account: {session.get('username')})")
        print(f"Vehicles ({len(vehicles)}):")
        for v in vehicles:
            has_key = v["id"] in keys
            ble_paired = bool((keys.get(v["id"]) or {}).get("ble_paired"))
            key_status = "enrolled + BLE paired" if (has_key and ble_paired) else (
                "enrolled (BLE pairing pending)" if has_key else "not enrolled (read-only)"
            )
            v_aliases = [a for a, target in aliases.items() if target == v["id"]]
            alias_str = f" | aliases: {', '.join(v_aliases)}" if v_aliases else ""
            print(
                f"  - {v['name']} | {v['model_year']} {v['model']} | VIN: {v['vin']} | "
                f"Key: {key_status}{alias_str}"
            )
    finally:
        await client.close()


async def cmd_vehicles(args: argparse.Namespace) -> None:
    await cmd_check(args)


def _format_vehicle_status(
    v: dict[str, Any],
    state: dict[str, Any],
    unit: str = "f",
    home: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cloud = state.get("cloudConnection") or {}
    loc = state.get("gnssLocation") or {}
    lat, lng = loc.get("latitude"), loc.get("longitude")
    is_home: bool | None = None
    dist_home_mi: float | None = None
    if (
        home
        and isinstance(home.get("latitude"), (int, float))
        and isinstance(home.get("longitude"), (int, float))
        and isinstance(lat, (int, float))
        and isinstance(lng, (int, float))
    ):
        dist_m = _haversine_meters(float(lat), float(lng), float(home["latitude"]), float(home["longitude"]))
        radius_m = float(home.get("radius_meters", 150.0))
        is_home = dist_m <= radius_m
        dist_home_mi = round(dist_m * M_TO_MILES, 2)

    soc = _val(state, "batteryLevel")
    limit = _val(state, "batteryLimit")
    capacity_kwh = _val(state, "batteryCapacity")
    dte_km = _val(state, "distanceToEmpty")
    dte_mi = round(dte_km * KM_TO_MILES, 1) if isinstance(dte_km, (int, float)) else None
    mileage_m = _val(state, "vehicleMileage")
    mileage_mi = round(mileage_m * M_TO_MILES, 1) if isinstance(mileage_m, (int, float)) else None
    cabin_c = _val(state, "cabinClimateInteriorTemperature")
    target_c = _val(state, "cabinClimateDriverTemperature")
    charger_state = _val(state, "chargerState")
    charger_status = _val(state, "chargerStatus")

    return {
        "id": v["id"],
        "vin": v["vin"],
        "name": v["name"],
        "model": v["model"],
        "model_year": v["model_year"],
        "online": cloud.get("isOnline"),
        "last_sync": cloud.get("lastSync"),
        "power_state": _val(state, "powerState"),
        "gear": _val(state, "gearStatus"),
        "drive_mode": _val(state, "driveMode"),
        "is_home": is_home,
        "distance_from_home_miles": dist_home_mi,
        "battery_soc_pct": round(soc, 1) if isinstance(soc, (int, float)) else soc,
        "charge_limit_pct": limit,
        "battery_capacity_kwh": round(capacity_kwh, 2) if isinstance(capacity_kwh, (int, float)) else capacity_kwh,
        "range_miles": dte_mi,
        "range_km": round(dte_km, 1) if isinstance(dte_km, (int, float)) else dte_km,
        "plugged_in": _is_plugged_in(charger_state, charger_status),
        "charger_state": charger_state,
        "charger_status": charger_status,
        "charge_port": _val(state, "chargePortState"),
        "time_to_end_of_charge_min": _val(state, "timeToEndOfCharge"),
        "remote_charging_available": _val(state, "remoteChargingAvailable"),
        "charger_derate_status": _val(state, "chargerDerateStatus"),
        "cabin_temp_c": round(cabin_c, 1) if isinstance(cabin_c, (int, float)) else cabin_c,
        "cabin_temp_f": round(_c_to_f(cabin_c), 1) if isinstance(cabin_c, (int, float)) else None,
        "target_temp_c": round(target_c, 1) if isinstance(target_c, (int, float)) else target_c,
        "target_temp_f": round(_c_to_f(target_c), 1) if isinstance(target_c, (int, float)) else None,
        "cabin_preconditioning_status": _val(state, "cabinPreconditioningStatus"),
        "cabin_preconditioning_type": _val(state, "cabinPreconditioningType"),
        "defrost_defog": _val(state, "defrostDefogStatus"),
        "pet_mode": _val(state, "petModeStatus"),
        "steering_wheel_heat": _val(state, "steeringWheelHeat"),
        "odometer_miles": mileage_mi,
        "twelve_volt_health": _val(state, "twelveVoltBatteryHealth"),
        "ota_current": _val(state, "otaCurrentVersion"),
        "ota_available": _val(state, "otaAvailableVersion"),
    }


def _print_status_block(s: dict[str, Any], unit: str) -> None:
    online_str = "online" if s["online"] else "offline"
    print(f"=== {s['name']} ({s['model_year']} {s['model']}) ===")
    print(f"  Status:   {s['power_state']} | {online_str} (last sync: {s['last_sync']})")
    soc_str = f"{s['battery_soc_pct']}%" if s["battery_soc_pct"] is not None else "n/a"
    lim_str = f"{s['charge_limit_pct']}%" if s["charge_limit_pct"] is not None else "n/a"
    rng_str = f"{s['range_miles']} mi ({s['range_km']} km)" if s["range_miles"] is not None else "n/a"
    print(f"  Battery:  {soc_str} SoC / {lim_str} limit | Range: {rng_str}")
    tte = _fmt_duration_minutes(s["time_to_end_of_charge_min"])
    print(
        f"  Charging: state={s['charger_state']} | status={s['charger_status']} | "
        f"port={s['charge_port']} | time remaining={tte}"
    )
    print(
        f"  Climate:  cabin={_fmt_temp(s['cabin_temp_c'], unit)} | "
        f"target={_fmt_temp(s['target_temp_c'], unit)} | "
        f"preconditioning={s['cabin_preconditioning_status']} ({s['cabin_preconditioning_type']}) | "
        f"defrost={s['defrost_defog']}"
    )
    if s["ota_available"] and s["ota_available"] not in {s["ota_current"], "0.0.0"}:
        print(f"  Software: {s['ota_current']} (update available: {s['ota_available']})")
    else:
        print(f"  Software: {s['ota_current']} | 12V: {s['twelve_volt_health']} | Odometer: {s['odometer_miles']} mi")


def _check_gql_vehicle_state(data: dict[str, Any], vehicle_name: str) -> dict[str, Any]:
    """Extract `vehicleState` from a GraphQL response and fail loudly on errors or empty state."""
    errors = data.get("errors")
    if errors:
        msgs = []
        if isinstance(errors, list):
            for err in errors[:3]:
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    msgs.append(err["message"])
        detail = "; ".join(msgs) if msgs else f"{len(errors) if isinstance(errors, list) else 1} error(s)"
        raise SystemExit(f"Error: Rivian GraphQL returned errors for '{vehicle_name}': {detail}")
    state = (data.get("data") or {}).get("vehicleState")
    if not isinstance(state, dict) or not state:
        raise SystemExit(f"Error: Rivian GraphQL returned empty vehicle state for '{vehicle_name}'.")
    return state


def _capabilities(vehicle, key):
    """Reflect client support without expanding the CLI's confirmed control surface."""
    features = vehicle["supported_features"]
    commands = {}
    for command in VehicleCommand:
        flag = parallax.vehicle_command_feature(command)
        commands[command.name] = {"feature": flag, "advertised": features.get(flag),
                                  "route": "parallax" if flag and features.get(flag) == "AVAILABLE" else "legacy"}
    return {"name": vehicle["name"], "model": vehicle["model"], "features": features,
            "key_enrolled": bool(key), "ble_paired": bool(key.get("ble_paired")),
            "client_commands": commands, "subscription_only": sorted(VEHICLE_STATES_SUBSCRIPTION_ONLY_PROPERTIES)}


def _reported_time(value):
    try:
        if isinstance(value, str) and not value.isdigit():
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
        numeric = float(value)
        return datetime.fromtimestamp(numeric/1000 if numeric > 1e11 else numeric, timezone.utc)
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def _trip_plan(status, estimate, args, now):
    """Return advice only. Perform time arithmetic in UTC, including across DST."""
    try:
        arrival = datetime.fromisoformat(args.arrival.replace("Z", "+00:00"))
        if arrival.tzinfo is None:
            raise ValueError
        zone = ZoneInfo(args.timezone) if args.timezone else arrival.tzinfo
    except (ValueError, ZoneInfoNotFoundError):
        raise SystemExit("Provide an ISO arrival with UTC offset and a valid destination time zone.")
    arrival = arrival.astimezone(timezone.utc)
    if arrival <= now:
        raise SystemExit("Arrival must be in the future.")
    def local(t):
        return t.astimezone(zone).isoformat(timespec="minutes")

    plan = dict(airport=args.airport, arrival=local(arrival), target_pct=args.target,
                cabin_f=args.cabin_f, climate_at=local(arrival-timedelta(minutes=args.climate_minutes)),
                charge_at=None, check_ins=[local(arrival-timedelta(minutes=m)) for m in (60, 30)
                                          if arrival-timedelta(minutes=m) > now])
    soc, capacity = status.get("battery_soc_pct"), status.get("battery_capacity_kwh")
    if status.get("plugged_in") is not True:
        return dict(plan, basis="unplugged" if status.get("plugged_in") is False else "plug status unknown")
    if not isinstance(soc, (int, float)) or not 0 <= soc <= 100:
        return dict(plan, basis="charge level unavailable")
    if soc >= args.target:
        return dict(plan, basis="target already reached")
    eta = status.get("time_to_end_of_charge_min")
    if (args.target == status.get("charge_limit_pct") and isinstance(eta, (int, float)) and eta > 0
            and status.get("charger_state") == "charging_active"):
        minutes, basis = eta, "vehicle ETA for current target"
    elif isinstance(capacity, (int, float)) and capacity > 0:
        observed = _reported_time(estimate.get("observed_kw_at"))
        measured = (estimate.get("observed_kw") if observed and status.get("charger_state") == "charging_active"
                    and 0 <= (now-observed).total_seconds() <= args.max_age_minutes*60 else None)
        rate = args.kw or measured or 4.0
        basis = "supplied net kW" if args.kw else "observed charging rate" if measured else "assumed 4 kW"
        minutes = 60 * capacity * (args.target - soc) / 100 / rate
        plan["net_kw"] = rate
    else:
        return dict(plan, basis="battery capacity unavailable")
    start = arrival - timedelta(minutes=math.ceil(minutes)+args.buffer_minutes)
    return dict(plan, basis=basis, minutes=math.ceil(minutes), charge_at=local(start),
                insufficient_lead_time=start < now, already_charging=status.get("charger_state") == "charging_active")


async def cmd_discovery(args):
    from vehicle_trends import trends
    if args.max_age_minutes <= 0:
        raise SystemExit("max-age-minutes must be positive.")
    if args.command == "trip-plan" and (args.kw is not None and (not math.isfinite(args.kw) or args.kw <= 0)
            or min(args.buffer_minutes, args.climate_minutes) < 0):
        raise SystemExit("Use positive charging power and nonnegative time buffers.")
    if args.input_kwh is not None and (not args.vehicle or not math.isfinite(args.input_kwh) or args.input_kwh <= 0):
        raise SystemExit("Meter input requires one selected vehicle and positive kWh.")
    client = _make_client(_load_session())
    try:
        vehicles = _extract_vehicles(await _fetch_user_info(client, include_phones=False))
        targets = [_resolve_vehicle(vehicles, args.vehicle, _load_aliases())] if args.vehicle else vehicles
        keys, now, results = _load_keys(), datetime.now(timezone.utc), []
        for v in targets:
            item = _capabilities(v, keys.get(v["id"]) or {})
            results.append(item)
            if args.command == "capabilities":
                continue
            wanted = set(STATUS_PROPERTIES | HEALTH_PROPERTIES)
            if args.command == "discover":
                wanted |= set(VEHICLE_STATE_PROPERTIES)
            wanted = {k for k in wanted if not re.search(r"location|address|token|key|password|secret", k, re.I)}
            async def read():
                return await (await client.get_vehicle_state(v["id"], properties=set(wanted))).json()
            try:
                payload = await _retry_read(read)
            except (RivianApiException, aiohttp.ClientError, TimeoutError):
                item.update(status="unknown", coverage="vehicle read failed")
                continue
            state = (payload.get("data") or {}).get("vehicleState") or {}
            fields = {k: {"available": _val(state, k) is not None,
                          "timestamp": state[k].get("timeStamp", state[k].get("timestamp"))
                          if isinstance(state.get(k), dict) else None} for k in sorted(wanted)}
            item["coverage"] = dict(requested=len(wanted), available=sum(x["available"] for x in fields.values()),
                                    errors=len(payload.get("errors") or []))
            if args.command == "discover":
                item["telemetry"] = fields
            if not state:
                item["status"] = "unknown"
                continue
            status = _format_vehicle_status(v, state, "f")
            # Do not fall back to cloud last_sync for telemetry freshness (mirrors vehicle_monitor.py).
            stamp = _reported_time(fields["batteryLevel"]["timestamp"])
            fresh = bool(stamp and -60 <= (now-stamp).total_seconds() <= args.max_age_minutes*60)
            item["last_sync"] = status.get("last_sync")
            item["sample_at"] = stamp.isoformat() if stamp else None
            item["fresh"] = fresh
            psi = {}
            if args.psi:
                try:
                    psi = await _fetch_tire_psi(client, v["id"])
                except (RivianApiException, aiohttp.ClientError, TimeoutError):
                    pass
                item["coverage"]["tire_readings"] = sum(x is not None for x in psi.values())
            health = _build_health_report(v, state, psi)
            path = CONFIG_DIR / ("observations-" + hashlib.sha256(v["id"].encode()).hexdigest()[:20] + ".json")
            rows = _read_json(path).get("rows", [])
            ev = vehicle_monitor.evidence(status, state, now, _reported_time, args.max_age_minutes)
            sample = dict(at=item["sample_at"], capacity=status["battery_capacity_kwh"],
                          soc=status["battery_soc_pct"], odometer=status["odometer_miles"],
                          plugged=status["plugged_in"] if ev["plug_known"] else None,
                          charging=ev["plug_known"] and status["charger_state"] == "charging_active",
                          is_home=status["is_home"] if ev["location_fresh"] else None,
                          psi=psi, input_kwh=args.input_kwh)
            prev_at = _reported_time(rows[-1].get("at")) if rows and isinstance(rows[-1], dict) else None
            if fresh and not payload.get("errors") and (prev_at is None or stamp > prev_at):
                rows = (rows+[sample])[-365:]
                if args.record:
                    _write_json(path, {"rows": rows})
            item["trends"] = trends(rows)
            item["alerts"] = health["alerts"] + item["trends"]["alerts"]
            incomplete = not fresh or payload.get("errors") or (args.psi and not psi)
            item["status"] = "unknown" if incomplete else "warning" if item["alerts"] else "healthy"
            if args.command == "trip-plan":
                item["plan"] = ({"basis": "refresh telemetry before planning"} if incomplete
                                else _trip_plan(status, item["trends"], args, now))
            if args.command != "discover":
                item.pop("client_commands", None)
                item.pop("subscription_only", None)
        print(json.dumps({"vehicles": results, "count": len(results)}, indent=2))
    finally:
        await client.close()


async def _guard_automation(client, vehicle, args):
    """Repeat eligibility checks immediately before a scheduled write."""
    key = getattr(args, "action_key", None)
    expected = getattr(args, "expected_limit", None)
    if key is None and expected is None:
        return
    async def _read_state() -> dict[str, Any]:
        resp = await client.get_vehicle_state(vehicle["id"], properties=set(STATUS_PROPERTIES))
        return await resp.json()

    data = await _retry_read(_read_state)
    state = (data.get("data") or {}).get("vehicleState") or {}
    if not state or data.get("errors"):
        raise SystemExit("Incomplete pre-command telemetry")
    status = _format_vehicle_status(vehicle, state, home=_load_home())
    evidence = vehicle_monitor.evidence(status, state, datetime.now(timezone.utc), _reported_time, 10)
    if expected is not None:
        if not evidence["limit_ready"] or status["charge_limit_pct"] != expected:
            raise SystemExit("Telemetry stale or charge limit changed. Replan.")
        if not (args.percent == 70 < expected or args.percent in (85, 100) and args.percent > expected):
            raise SystemExit("Outside approved automated limit changes")
    if key is not None:
        if not evidence["trip_ready"]:
            raise SystemExit("Vehicle ineligible or stale for automated trip preparation")
        if args.command == "climate" and (args.defrost or args.unit != "f" or args.temp != "69"):
            raise SystemExit("Outside approved cabin settings")
        vehicle_monitor.action_window(CONFIG_DIR, vehicle["id"], _read_json, _write_json,
                                      datetime.now(timezone.utc), key=key, location=getattr(args, "location", None))


async def cmd_status(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    home = _load_home()
    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicles = _extract_vehicles(user_info)
        targets = [_resolve_vehicle(vehicles, args.vehicle, aliases)] if args.vehicle else vehicles

        async def _poll_status(v: dict[str, Any]) -> dict[str, Any]:
            async def _do() -> dict[str, Any]:
                resp = await client.get_vehicle_state(v["id"], properties=set(STATUS_PROPERTIES))
                return await resp.json()

            data = await _retry_read(_do)
            state = _check_gql_vehicle_state(data, v["name"])
            status = _format_vehicle_status(v, state, args.unit, home=home)
            if not (args.monitor or args.record or args.calendar_file or args.miles is not None):
                return status
            if data.get("errors") or not state:
                raise SystemExit("Incomplete vehicle state for monitoring")
            from vehicle_planning import plan
            now = datetime.now(timezone.utc)
            status.update(vehicle_monitor.evidence(status, state, now, _reported_time, args.max_age_minutes))
            status["charging_features"] = {k: val for k, val in v["supported_features"].items()
                                           if "charg" in k.casefold()}
            rows = vehicle_monitor.update_history(status, CONFIG_DIR, _read_json, _write_json, now, args.record)
            inputs = dict(status)
            if not (status["plug_known"] or status["last_known"]):
                inputs["plugged_in"] = None
            if not (status["location_fresh"] or status["last_known"]):
                inputs["is_home"] = None
            if not (status["fresh"] or status["last_known"]):
                inputs["last_sync"] = None
            status["plan"] = plan(inputs, rows, now, miles=args.miles, departure=args.departure,
                                  forecast_f=args.forecast_f, available_minutes=args.available_minutes)
            if not status["limit_ready"]:
                status["plan"]["charge_limit_suggestion_pct"] = None
            if args.calendar_file:
                status["calendar"] = vehicle_monitor.calendar_review(args, status, now)
                if args.record and status["trip_ready"] and status["calendar"]["status"] == "ready":
                    vehicle_monitor.action_window(CONFIG_DIR, v["id"], _read_json, _write_json, now,
                                                  review=status["calendar"])
            return status

        if args.max_age_minutes <= 0 or ((args.calendar_file or args.miles is not None) and not args.vehicle):
            raise SystemExit("Use a positive freshness window and select a vehicle for trip planning")
        results = list(await asyncio.gather(*(_poll_status(v) for v in targets)))
        if args.record and not args.vehicle:
            vehicle_monitor.update_fleet(results, CONFIG_DIR, _read_json, _write_json)

        if getattr(args, "log_health", False):
            _record_battery_health_entries(results, source="status")

        if args.json:
            print(json.dumps(results if not args.vehicle else results[0], indent=2))
            return

        for idx, s in enumerate(results):
            if idx:
                print()
            _print_status_block(s, args.unit)
    finally:
        await client.close()


async def _fetch_tire_psi(client: Rivian, vehicle_id: str, timeout: float = 6.0) -> dict[str, float | None]:
    got: dict[str, Any] = {}
    ready = asyncio.Event()

    def _on_update(msg: dict[str, Any]) -> None:
        vs = ((msg.get("payload") or {}).get("data") or {}).get("vehicleState") or {}
        for k in TIRE_PSI_SUBSCRIPTION_PROPERTIES:
            if k in vs and vs[k] is not None:
                entry = vs[k]
                got[k] = entry.get("value") if isinstance(entry, dict) else entry
        if got:
            ready.set()

    unsub = await client.subscribe_for_vehicle_updates(
        vehicle_id, _on_update, properties=set(TIRE_PSI_SUBSCRIPTION_PROPERTIES)
    )
    if not unsub:
        return {}
    try:
        try:
            await asyncio.wait_for(ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
    finally:
        await unsub()

    result: dict[str, float | None] = {}
    for k, raw in got.items():
        if isinstance(raw, (int, float)):
            # Rivian reports tirePressure* in bar (typically ~2.5-3.8 bar) or PSI (>10)
            psi = raw * BAR_TO_PSI if raw < 10.0 else float(raw)
            result[k] = round(psi, 1)
        else:
            result[k] = None
    return result


def _build_health_report(
    v: dict[str, Any], state: dict[str, Any], tire_psi: dict[str, float | None]
) -> dict[str, Any]:
    cloud = state.get("cloudConnection") or {}
    mileage_m = _val(state, "vehicleMileage")
    odometer_mi = round(mileage_m * M_TO_MILES, 1) if isinstance(mileage_m, (int, float)) else None
    cap_kwh = _val(state, "batteryCapacity")
    cap_kwh_r = round(cap_kwh, 2) if isinstance(cap_kwh, (int, float)) else cap_kwh

    tires = {
        "FL": {"status": _val(state, "tirePressureStatusFrontLeft"), "psi": tire_psi.get("tirePressureFrontLeft")},
        "FR": {"status": _val(state, "tirePressureStatusFrontRight"), "psi": tire_psi.get("tirePressureFrontRight")},
        "RL": {"status": _val(state, "tirePressureStatusRearLeft"), "psi": tire_psi.get("tirePressureRearLeft")},
        "RR": {"status": _val(state, "tirePressureStatusRearRight"), "psi": tire_psi.get("tirePressureRearRight")},
    }
    btm_modules = {
        "FF": _val(state, "btmFfHardwareFailureStatus"),
        "IC": _val(state, "btmIcHardwareFailureStatus"),
        "LFD": _val(state, "btmLfdHardwareFailureStatus"),
        "OC": _val(state, "btmOcHardwareFailureStatus"),
        "RF": _val(state, "btmRfHardwareFailureStatus"),
        "RFD": _val(state, "btmRfdHardwareFailureStatus"),
    }
    windows_cal = {
        "FL": _val(state, "windowFrontLeftCalibrated"),
        "FR": _val(state, "windowFrontRightCalibrated"),
        "RL": _val(state, "windowRearLeftCalibrated"),
        "RR": _val(state, "windowRearRightCalibrated"),
    }

    alerts: list[str] = []
    if cloud.get("isOnline") is False:
        alerts.append("Vehicle is offline")
    v12 = _val(state, "twelveVoltBatteryHealth")
    if v12 and str(v12).upper() != "NORMAL_OPERATION":
        alerts.append(f"12V battery health: {v12}")
    hv_therm = _val(state, "batteryHvThermalEvent")
    if hv_therm and str(hv_therm).lower() not in {"off", "none"}:
        alerts.append(f"HV battery thermal event: {hv_therm}")
    hv_prop = _val(state, "batteryHvThermalEventPropagation")
    if hv_prop and str(hv_prop).lower() != "nominal":
        alerts.append(f"HV thermal propagation: {hv_prop}")
    derate = _val(state, "chargerDerateStatus")
    if derate and str(derate).upper() != "NONE":
        alerts.append(f"Charger derate active: {derate}")
    brake = _val(state, "brakeFluidLow")
    if brake and str(brake).lower() not in {"false", "0", "normal", "ok"}:
        alerts.append(f"Brake fluid low: {brake}")
    wiper = _val(state, "wiperFluidState")
    if wiper and str(wiper).lower() not in {"normal", "ok"}:
        alerts.append(f"Wiper fluid: {wiper}")
    for corner, tinfo in tires.items():
        if tinfo["status"] and str(tinfo["status"]).upper() != "OK":
            alerts.append(f"Tire {corner}: {tinfo['status']}")
    for mod_name, dtc in btm_modules.items():
        if dtc and str(dtc).lower() != "dtc_not_set":
            alerts.append(f"Hardware DTC ({mod_name}): {dtc}")
    for corner, cal in windows_cal.items():
        if cal and str(cal).lower() != "calibrated":
            alerts.append(f"Window {corner} calibration: {cal}")
    if str(_val(state, "alarmSoundStatus") or "").lower() == "true":
        alerts.append("Alarm sound active")
    if str(_val(state, "serviceMode") or "").lower() == "on":
        alerts.append("Service mode is ON")
    ota_curr = _val(state, "otaCurrentVersion")
    ota_avail = _val(state, "otaAvailableVersion")
    if ota_avail and ota_avail not in {ota_curr, "0.0.0"}:
        alerts.append(f"OTA update available: {ota_avail}")

    return {
        "id": v["id"],
        "name": v["name"],
        "model": v["model"],
        "model_year": v["model_year"],
        "online": cloud.get("isOnline"),
        "last_sync": cloud.get("lastSync"),
        "odometer_miles": odometer_mi,
        "hv_battery_capacity_kwh": cap_kwh_r,
        "hv_battery_cell_type": _val(state, "batteryCellType"),
        "hv_thermal_event": hv_therm,
        "hv_thermal_propagation": hv_prop,
        "limited_regen_cold": _val(state, "limitedRegenCold"),
        "limited_accel_cold": _val(state, "limitedAccelCold"),
        "charger_derate": derate,
        "twelve_volt_health": v12,
        "brake_fluid_low": brake,
        "wiper_fluid": wiper,
        "tires": tires,
        "hardware_dtcs": btm_modules,
        "windows_calibrated": windows_cal,
        "ota_current": ota_curr,
        "ota_status": _val(state, "otaCurrentStatus"),
        "alerts": alerts,
    }


def _print_health_block(h: dict[str, Any]) -> None:
    status_tag = "ALL CLEAR" if not h["alerts"] else f"{len(h['alerts'])} ALERT(S)"
    print(f"=== {h['name']} ({h['model_year']} {h['model']}) — {status_tag} ===")
    print(f"  Odometer:  {h['odometer_miles']} mi | Online: {h['online']} (last sync: {h['last_sync']})")
    cap_str = f"{h['hv_battery_capacity_kwh']} kWh" if h["hv_battery_capacity_kwh"] is not None else "n/a"
    cell_str = f" ({h['hv_battery_cell_type']})" if h["hv_battery_cell_type"] else ""
    print(
        f"  HV Pack:   {cap_str}{cell_str} | thermal={h['hv_thermal_event']}/{h['hv_thermal_propagation']} | "
        f"cold_regen={h['limited_regen_cold']} | cold_accel={h['limited_accel_cold']} | derate={h['charger_derate']}"
    )
    print(f"  12V Pack:  {h['twelve_volt_health']} | Wiper fluid: {h['wiper_fluid']} | Brake fluid low: {h['brake_fluid_low']}")
    tire_parts = []
    for corner in ("FL", "FR", "RL", "RR"):
        t = h["tires"][corner]
        st = t["status"] if t["status"] is not None else "n/a"
        psi_str = f" ({t['psi']} psi)" if t["psi"] is not None else ""
        tire_parts.append(f"{corner}={st}{psi_str}")
    print(f"  Tires:     {', '.join(tire_parts)}")
    reported_dtcs = {k: v for k, v in h["hardware_dtcs"].items() if v is not None}
    if reported_dtcs:
        faults = [f"{k}={v}" for k, v in reported_dtcs.items() if str(v).lower() != "dtc_not_set"]
        dtc_summary = ", ".join(faults) if faults else f"none ({len(reported_dtcs)} modules OK)"
    else:
        dtc_summary = "n/a"
    print(f"  HW DTCs:   {dtc_summary} | Software: {h['ota_current']} ({h['ota_status']})")
    if h["alerts"]:
        print("  Alerts:")
        for a in h["alerts"]:
            print(f"    - {a}")


async def cmd_health(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicles = _extract_vehicles(user_info)
        targets = [_resolve_vehicle(vehicles, args.vehicle, aliases)] if args.vehicle else vehicles

        async def _poll_health(v: dict[str, Any]) -> dict[str, Any]:
            async def _do() -> dict[str, Any]:
                resp = await client.get_vehicle_state(v["id"], properties=set(HEALTH_PROPERTIES))
                return await resp.json()

            data = await _retry_read(_do)
            state = _check_gql_vehicle_state(data, v["name"])
            tire_psi = await _fetch_tire_psi(client, v["id"]) if args.psi else {}
            return _build_health_report(v, state, tire_psi)

        reports = list(await asyncio.gather(*(_poll_health(v) for v in targets)))

        if getattr(args, "log_health", False):
            _record_battery_health_entries(reports, source="health")

        if args.alerts_only:
            reports = [r for r in reports if r["alerts"]]

        if args.json:
            out = reports if (not args.vehicle or args.alerts_only) else reports[0]
            print(json.dumps(out, indent=2))
            return

        if not reports:
            print("All Rivian vehicles healthy — no active alerts.")
            return

        for idx, r in enumerate(reports):
            if idx:
                print()
            _print_health_block(r)
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# HV Battery Health History Logging & Trend Reporting
# ---------------------------------------------------------------------------


def _record_battery_health_entries(items: list[dict[str, Any]], source: str) -> None:
    """Append one JSONL snapshot per vehicle to `BATTERY_HEALTH_LOG_FILE`."""
    _ensure_config_dir()
    recorded_at = datetime.now(timezone.utc).isoformat()
    fd = os.open(
        str(BATTERY_HEALTH_LOG_FILE),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        stat.S_IRUSR | stat.S_IWUSR,
    )
    try:
        os.chmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        fh = os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        for item in items:
            # Normalize capacity/derate keys across both `status` and `health` payloads.
            cap_kwh = item.get("hv_battery_capacity_kwh")
            if cap_kwh is None:
                cap_kwh = item.get("battery_capacity_kwh")
            derate = item.get("charger_derate")
            if derate is None:
                derate = item.get("charger_derate_status")
            entry = {
                "recorded_at": recorded_at,
                "source": source,
                "id": item.get("id"),
                "name": item.get("name"),
                "model": item.get("model"),
                "model_year": item.get("model_year"),
                "online": item.get("online"),
                "last_sync": item.get("last_sync"),
                "odometer_miles": item.get("odometer_miles"),
                "hv_battery_capacity_kwh": cap_kwh,
                "battery_soc_pct": item.get("battery_soc_pct"),
                "charge_limit_pct": item.get("charge_limit_pct"),
                "plugged_in": item.get("plugged_in"),
                "twelve_volt_health": item.get("twelve_volt_health"),
                "charger_derate": derate,
            }
            fh.write(json.dumps(entry) + "\n")


def _load_battery_health_history() -> list[dict[str, Any]]:
    """Read all recorded HV battery health snapshots from `BATTERY_HEALTH_LOG_FILE`."""
    if not BATTERY_HEALTH_LOG_FILE.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in BATTERY_HEALTH_LOG_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


async def cmd_battery_history(args: argparse.Namespace) -> None:
    """Display logged HV battery capacity and health trends per vehicle."""
    records = _load_battery_health_history()
    if args.vehicle:
        q = args.vehicle.strip().lower()
        aliases = _load_aliases()
        mapped = aliases.get(q, q).lower()
        records = [
            r
            for r in records
            if q in {
                str(r.get("id", "")).lower(),
                str(r.get("name", "")).lower(),
                str(r.get("model", "")).lower(),
            }
            or mapped in {
                str(r.get("id", "")).lower(),
                str(r.get("name", "")).lower(),
                str(r.get("model", "")).lower(),
            }
        ]

    # Group snapshots by vehicle ID (or name+model fallback) while preserving order.
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        key = str(rec.get("id") or f"{rec.get('name')}:{rec.get('model')}")
        grouped.setdefault(key, []).append(rec)

    limit = max(1, args.limit)
    if args.json:
        out = {k: v[-limit:] for k, v in grouped.items()}
        print(json.dumps(out, indent=2))
        return

    if not grouped:
        print(f"No HV battery health history recorded yet ({BATTERY_HEALTH_LOG_FILE}).")
        return

    for idx, (_key, entries) in enumerate(grouped.items()):
        if idx:
            print()
        latest = entries[-1]
        name = latest.get("name") or latest.get("id")
        model = f"{latest.get('model_year', '')} {latest.get('model', '')}".strip()
        print(f"=== {name} ({model}) — {len(entries)} snapshot(s) ===")

        # Compute earliest-to-latest capacity delta across entries with numeric kWh.
        cap_entries = [e for e in entries if isinstance(e.get("hv_battery_capacity_kwh"), (int, float))]
        if len(cap_entries) >= 2:
            first_c = cap_entries[0]["hv_battery_capacity_kwh"]
            last_c = cap_entries[-1]["hv_battery_capacity_kwh"]
            delta_kwh = round(last_c - first_c, 2)
            sign = "+" if delta_kwh > 0 else ""
            print(f"  Capacity Trend: {first_c} kWh -> {last_c} kWh ({sign}{delta_kwh} kWh)")
        elif cap_entries:
            print(f"  Latest Capacity: {cap_entries[-1]['hv_battery_capacity_kwh']} kWh")

        for e in entries[-limit:]:
            ts = str(e.get("recorded_at", ""))[:19].replace("T", " ")
            cap = f"{e['hv_battery_capacity_kwh']} kWh" if e.get("hv_battery_capacity_kwh") is not None else "n/a"
            odo = f"{e['odometer_miles']} mi" if e.get("odometer_miles") is not None else "n/a"
            soc = f"{e['battery_soc_pct']}%" if e.get("battery_soc_pct") is not None else "n/a"
            v12 = e.get("twelve_volt_health") or "n/a"
            print(f"  - {ts}Z | {cap} | {odo} | SoC {soc} | 12V {v12}")


def _sanitize_charging_schedule(sc: dict[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in sc.items() if k != "__typename"}
    if isinstance(cleaned.get("location"), dict):
        cleaned["location"] = {k: v for k, v in cleaned["location"].items() if k != "__typename"}
    return cleaned


def _summarize_charging_schedule(sc: dict[str, Any]) -> dict[str, Any]:
    return {
        "enabled": sc.get("enabled"),
        "weekDays": sc.get("weekDays"),
        "startTime": sc.get("startTime"),
        "duration": sc.get("duration"),
        "amperage": sc.get("amperage"),
    }


async def _charging_schedule_data(request: Awaitable[aiohttp.ClientResponse], error: str) -> dict[str, Any]:
    """Extract a complete GraphQL data object without logging response payloads."""
    logger = logging.getLogger(Rivian.__module__)
    previous_disabled = logger.disabled
    logger.disabled = True
    try:
        response = await request
        response.raise_for_status()
        payload = await response.json()
    except (
        RivianApiException, aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError, KeyError,
    ):
        raise SystemExit(error) from None
    finally:
        logger.disabled = previous_disabled

    if (
        not isinstance(payload, dict)
        or payload.get("errors") not in (None, [])
        or not isinstance(payload.get("data"), dict)
    ):
        raise SystemExit(error)
    return payload["data"]


def _valid_charging_schedule(schedule: Any) -> bool:
    """Require the full schedule returned by the Rivian client's query."""
    if not isinstance(schedule, dict):
        return False
    days = schedule.get("weekDays")
    if (
        not isinstance(days, list)
        or any(not isinstance(day, str) for day in days)
        or any(type(schedule.get(key)) is not int for key in ("startTime", "duration", "amperage"))
        or type(schedule.get("enabled")) is not bool
        or "location" not in schedule
    ):
        return False
    location = schedule["location"]
    return location is None or (
        isinstance(location, dict)
        and all(
            type(location.get(key)) in (int, float) and -limit <= location[key] <= limit
            for key, limit in (("latitude", 90), ("longitude", 180))
        )
    )


async def _read_charging_schedules(client: Rivian, vehicle_id: str, error: str) -> list[dict[str, Any]]:
    data = await _charging_schedule_data(client.get_charging_schedules(vehicle_id), error)
    vehicle = data.get("getVehicle")
    schedules = vehicle.get("chargingSchedules") if isinstance(vehicle, dict) else None
    if not isinstance(schedules, list) or not all(map(_valid_charging_schedule, schedules)):
        raise SystemExit(error)
    return schedules


def _charging_schedule_preview_id(
    vehicle_id: str, action: str, schedules: list[dict[str, Any]], indices: set[int],
) -> str:
    """Bind approval to the complete ordered schedule state and the selected operation."""
    try:
        snapshot = json.dumps(
            [vehicle_id, action, list(map(_sanitize_charging_schedule, schedules)), sorted(indices)],
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
    except (ValueError, TypeError):
        raise SystemExit("Error: Unable to preview malformed charging schedules.") from None
    return hashlib.sha256(snapshot.encode()).hexdigest()


async def cmd_charging_schedules(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        schedules = await _read_charging_schedules(
            client, vehicle["id"], "Error: Unable to read complete Rivian charging schedules.",
        )

        if args.clear or args.delete:
            if args.clear:
                remove_set = set(range(1, len(schedules) + 1))
                action = "clear_charging_schedules"
            else:
                if not schedules:
                    raise SystemExit("Error: No charging schedules configured to delete.")
                invalid = [idx for idx in args.delete if idx < 1 or idx > len(schedules)]
                if invalid:
                    raise SystemExit(
                        f"Error: Invalid charging schedule index(es) {invalid}. "
                        f"Valid range is 1..{len(schedules)}."
                    )
                remove_set = set(args.delete)
                action = "delete_charging_schedules"

            removed = [
                {"index": i, **_summarize_charging_schedule(sc)}
                for i, sc in enumerate(schedules, 1)
                if i in remove_set
            ]
            remaining = [
                _sanitize_charging_schedule(sc)
                for i, sc in enumerate(schedules, 1)
                if i not in remove_set
            ]
            preview_id = _charging_schedule_preview_id(vehicle["id"], action, schedules, remove_set)
            preview = {
                "action": action,
                "vehicle": vehicle["name"],
                "vehicle_id": vehicle["id"],
                "preview_id": preview_id,
                "current_count": len(schedules),
                "removing_count": len(removed),
                "remaining_count": len(remaining),
                "removing": removed,
            }
            if args.dry_run or not args.confirm:
                if not args.json:
                    print("DRY RUN (no command sent). Pass --confirm and the displayed --preview-id to execute:")
                print(json.dumps(preview, indent=2))
                return
            if args.preview_id != preview_id:
                raise SystemExit(
                    "Error: A matching --preview-id is required. "
                    "Run the same action with --dry-run to review the current schedules."
                )

            write_error = "Error: Rivian did not confirm the update. Check current schedules before retrying."
            write_data = await _charging_schedule_data(
                client.set_charging_schedules(vehicle["id"], remaining), write_error,
            )
            result = write_data.get("setChargingSchedules")
            if not isinstance(result, dict) or result.get("success") is not True:
                raise SystemExit(write_error)
            verify_error = "Error: Could not verify the update. Check current schedules before retrying."
            observed = await _read_charging_schedules(client, vehicle["id"], verify_error)
            if list(map(_sanitize_charging_schedule, observed)) != remaining:
                raise SystemExit(verify_error)

            if args.json:
                print(
                    json.dumps(
                        {
                            "vehicle": vehicle["name"],
                            "action": action,
                            "removed_count": len(removed),
                            "remaining_count": len(remaining),
                            "verified": True,
                        },
                        indent=2,
                    )
                )
                return
            print(
                f"Updated and verified charging schedules for {vehicle['name']}: "
                f"removed {len(removed)}, {len(remaining)} remaining."
            )
            return

        if args.json:
            print(json.dumps({"vehicle": vehicle["name"], "schedules": schedules}, indent=2))
            return
        print(f"Charging schedules for {vehicle['name']}:")
        if not schedules:
            print("  (none configured)")
            return
        for idx, sc in enumerate(schedules, 1):
            days = ", ".join(sc.get("weekDays") or [])
            print(
                f"  {idx}. enabled={sc.get('enabled')} | days={days} | "
                f"start={sc.get('startTime')} | duration={sc.get('duration')}m | amps={sc.get('amperage')}A"
            )
    finally:
        await client.close()


async def cmd_enroll_key(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        preview = {
            "action": "enroll_phone_key",
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "device_name": args.device_name,
            "device_type": args.device_type,
        }
        if not _require_confirm(args, preview):
            return

        public_key, private_key = generate_key_pair()
        ok = await client.enroll_phone(
            user_id=user_info["id"],
            vehicle_id=vehicle["id"],
            device_type=args.device_type,
            device_name=args.device_name,
            public_key=public_key,
        )
        if not ok:
            raise SystemExit("Error: Rivian API declined phone key enrollment (check phone key slot limit).")

        # Re-fetch user info to obtain vasPhoneId and identityId
        refreshed = await _fetch_user_info(client, include_phones=True)
        matched = _find_matching_enrolled_phone(refreshed, vehicle["id"], public_key) or {}
        keys = _load_keys()
        keys[vehicle["id"]] = {
            "vehicle_name": vehicle["name"],
            "device_name": args.device_name,
            "public_key": public_key,
            "private_key": private_key,
            "vas_phone_id": matched.get("vas_phone_id", ""),
            "identity_id": matched.get("identity_id", ""),
            "vas_vehicle_id": vehicle.get("vas_vehicle_id", ""),
            "vehicle_public_key": vehicle.get("vehicle_public_key", ""),
            "ble_paired": False,
            "enrolled_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_keys(keys)
        print(f"Phone key enrolled for {vehicle['name']} and saved to {KEYS_FILE} (chmod 600).")
        print("Next step: To activate signed vehicle commands, sit inside/near the vehicle,")
        print(f"tap 'Set Up' for '{args.device_name}' on the Rivian touchscreen, and run:")
        print(f"  {sys.argv[0]} pair-ble \"{vehicle['name']}\"")
    finally:
        await client.close()


async def cmd_pair_ble(args: argparse.Namespace) -> None:
    try:
        from rivian import ble  # type: ignore
    except ImportError as exc:
        raise SystemExit(
            "Error: BLE pairing requires `bleak`. Install it in the skill venv:\n"
            "  ~/.agents/skills/rivian/.venv/bin/python3 -m pip install \"rivian-python-client[ble]\""
        ) from exc

    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        key_rec = _get_vehicle_key_record(vehicle, user_info)
    finally:
        await client.close()

    print(f"Scanning for '{ble.DEVICE_LOCAL_NAME}' via Bluetooth to pair {vehicle['name']}...")
    device = await ble.find_phone_key()
    if not device:
        raise SystemExit(
            "Error: Could not find 'Rivian Phone Key' over Bluetooth. "
            "Make sure you are in/near the vehicle and have tapped 'Set Up' for the key on the Rivian screen."
        )

    ok = await ble.pair_phone(
        device=device,
        phone_id=key_rec["vas_phone_id"],
        vas_vehicle_id=key_rec["vas_vehicle_id"],
        vehicle_key=key_rec["vehicle_public_key"],
        private_key=key_rec["private_key"],
    )
    if not ok:
        raise SystemExit("Error: BLE pairing failed. Verify you are in the right vehicle and try again.")

    keys = _load_keys()
    keys[vehicle["id"]]["ble_paired"] = True
    keys[vehicle["id"]]["ble_paired_at"] = datetime.now(timezone.utc).isoformat()
    _save_keys(keys)
    print(f"Successfully BLE-paired '{vehicle['name']}'! Cloud vehicle commands are now enabled.")


async def cmd_charge(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)

        if args.charge_action == "start":
            command = VehicleCommand.START_CHARGING
            params = None
        elif args.charge_action == "stop":
            command = VehicleCommand.STOP_CHARGING
            params = None
        elif args.charge_action == "limit":
            if not (50 <= args.percent <= 100):
                raise SystemExit("Error: Charge limit must be between 50 and 100 (%).")
            command = VehicleCommand.CHARGING_LIMITS
            params = {"SOC_limit": args.percent}
        else:
            raise SystemExit(f"Unknown charge action: {args.charge_action}")

        preview = {
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "command": str(command),
            "params": params or {},
            "transport": args.transport,
        }
        if not _require_confirm(args, preview):
            return
        await _guard_automation(client, vehicle, args)

        key_rec = _get_vehicle_key_record(vehicle, user_info)
        res = await _dispatch_vehicle_command(
            client,
            vehicle,
            key_rec,
            command,
            params,
            transport=args.transport,
            wait=args.wait,
        )
        print(json.dumps(res, indent=2))
        if args.wait:
            err = _check_wait_result(res)
            if err:
                raise SystemExit(f"Error: {err}")
    finally:
        await client.close()


async def cmd_climate(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)

        actions: list[tuple[VehicleCommand, dict[str, Any] | None]] = []
        if args.climate_action == "on":
            actions.append((VehicleCommand.VEHICLE_CABIN_PRECONDITION_ENABLE, None))
            if args.temp is not None:
                temp_c = _parse_target_temp_c(args.temp, args.unit)
                actions.append((VehicleCommand.CABIN_PRECONDITIONING_SET_TEMP, {"HVAC_set_temp": temp_c}))
            if args.defrost:
                actions.append((VehicleCommand.CABIN_HVAC_DEFROST_DEFOG, {"level": 1}))
        elif args.climate_action == "off":
            actions.append((VehicleCommand.VEHICLE_CABIN_PRECONDITION_DISABLE, None))
        elif args.climate_action == "temp":
            temp_c = _parse_target_temp_c(args.degrees, args.unit)
            actions.append((VehicleCommand.CABIN_PRECONDITIONING_SET_TEMP, {"HVAC_set_temp": temp_c}))
        elif args.climate_action == "defrost":
            level = 1 if args.state == "on" else 0
            actions.append((VehicleCommand.CABIN_HVAC_DEFROST_DEFOG, {"level": level}))
        else:
            raise SystemExit(f"Unknown climate action: {args.climate_action}")

        preview = {
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "commands": [{"command": str(c), "params": p or {}} for c, p in actions],
            "transport": args.transport,
        }
        if not _require_confirm(args, preview):
            return
        await _guard_automation(client, vehicle, args)

        key_rec = _get_vehicle_key_record(vehicle, user_info)
        results = []
        for command, params in actions:
            res = await _dispatch_vehicle_command(
                client,
                vehicle,
                key_rec,
                command,
                params,
                transport=args.transport,
                wait=args.wait,
            )
            results.append(res)
        print(json.dumps(results if len(results) > 1 else results[0], indent=2))
        if args.wait:
            errors = [err for res in results if (err := _check_wait_result(res))]
            if errors:
                raise SystemExit("Error: " + "; ".join(errors))
    finally:
        await client.close()


async def cmd_wake(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=True)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        preview = {
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "command": str(VehicleCommand.WAKE_VEHICLE),
        }
        if not _require_confirm(args, preview):
            return

        key_rec = _get_vehicle_key_record(vehicle, user_info)
        res = await _dispatch_vehicle_command(
            client,
            vehicle,
            key_rec,
            VehicleCommand.WAKE_VEHICLE,
            transport="legacy",
            wait=args.wait,
        )
        print(json.dumps(res, indent=2))
        if args.wait:
            err = _check_wait_result(res)
            if err:
                raise SystemExit(f"Error: {err}")
    finally:
        await client.close()


async def cmd_send_location(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        preview = {
            "action": "send_location_to_vehicle",
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "location": args.location,
        }
        if not _require_confirm(args, preview):
            return
        await _guard_automation(client, vehicle, args)

        resp = await client.send_location_to_vehicle(vehicle["id"], args.location)
        data = await resp.json()
        pub = (((data.get("data") or {}).get("parseAndShareLocationToVehicle") or {}).get("publishResponse")) or {}
        result_code = pub.get("result")
        print(json.dumps({"vehicle": vehicle["name"], "response": data}, indent=2))
        if data.get("errors") or result_code != 0:
            raise SystemExit(
                f"Error: Rivian declined navigation destination for '{vehicle['name']}' (result={result_code})."
            )
    finally:
        await client.close()


async def cmd_drive_time(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        async def _get_loc() -> dict[str, Any]:
            resp = await client.get_vehicle_state(vehicle["id"], properties={"gnssLocation"})
            return await resp.json()

        data = await _retry_read(_get_loc)
        state = _check_gql_vehicle_state(data, vehicle["name"])
        loc = state.get("gnssLocation") or {}
        lat, lng = loc.get("latitude"), loc.get("longitude")
        if lat is None or lng is None:
            raise SystemExit(f"Error: Could not read GPS location for '{vehicle['name']}'.")

        if args.origin:
            matches = await _retry_read(lambda: client.search_places(args.origin, float(lat), float(lng)))
            if not matches:
                raise SystemExit("Unable to resolve previous stop")
            origin = matches[0]
            coordinate = (origin.get("location") or {}).get("coordinate") or {}
            lat, lng = coordinate.get("latitude"), coordinate.get("longitude")
            if lat is None or lng is None:
                raise SystemExit("Previous stop has no coordinates")
        results = await _retry_read(lambda: client.search_places(args.destination, float(lat), float(lng)))
        if not results:
            raise SystemExit(f"Error: No Rivian place match found for '{args.destination}'.")
        top = results[0]
        drive = top.get("driveDetails") or {}
        dist_m = drive.get("driveDistance")
        dur_s = drive.get("driveDuration")
        if not isinstance(dist_m, (int, float)) or isinstance(dist_m, bool) or not isinstance(dur_s, (int, float)) or isinstance(dur_s, bool):
            raise SystemExit(
                f"Error: Rivian returned a place match for '{args.destination}' without drive distance/duration."
            )
        out = {
            "vehicle": vehicle["name"],
            "destination_query": args.destination,
            "origin_address": (origin.get("location") or {}).get("formattedAddress") if args.origin else None,
            "matched_name": top.get("name"),
            "address": (top.get("location") or {}).get("formattedAddress"),
            "drive_distance_miles": round(dist_m * M_TO_MILES, 1),
            "drive_duration_minutes": int(round(dur_s / 60.0)),
        }
        if args.json:
            print(json.dumps(out, indent=2))
            return
        print(
            f"{out['matched_name']} ({out['address']}): "
            f"{out['drive_distance_miles']} mi, ~{out['drive_duration_minutes']} min from {vehicle['name']}"
        )
    finally:
        await client.close()


async def cmd_departure_schedule_create(args: argparse.Namespace) -> None:
    session = _load_session()
    client = _make_client(session)
    aliases = _load_aliases()
    try:
        hour_s, min_s = args.time.split(":")
        starts_at_min = int(hour_s) * 60 + int(min_s)
        if not (0 <= starts_at_min < 1440):
            raise ValueError
    except ValueError as exc:
        raise SystemExit("Error: --time must be HH:MM in 24-hour format (e.g. 07:30).") from exc

    day_map = {
        "mon": "Monday",
        "monday": "Monday",
        "tue": "Tuesday",
        "tuesday": "Tuesday",
        "wed": "Wednesday",
        "wednesday": "Wednesday",
        "thu": "Thursday",
        "thursday": "Thursday",
        "fri": "Friday",
        "friday": "Friday",
        "sat": "Saturday",
        "saturday": "Saturday",
        "sun": "Sunday",
        "sunday": "Sunday",
    }
    days = []
    for raw_day in args.days.split(","):
        key = raw_day.strip().lower()
        if key not in day_map:
            raise SystemExit(f"Error: Invalid day '{raw_day}'. Use Mon,Tue,Wed,Thu,Fri,Sat,Sun.")
        days.append(day_map[key])

    temp_c = _parse_target_temp_c(args.temp, args.unit)
    schedule = {
        "name": args.name,
        "isEnabled": True,
        "repeatsWeekly": {
            "days": days,
            "startsAtMin": starts_at_min,
            "skippedOn": [],
        },
        "departureSettings": {
            "shouldOverrideChargeSchedule": bool(args.override_charge_schedule),
            "comfortSettings": {
                "cabinTempCelsius": int(round(temp_c)),
                "frontDefogDefrost": "On" if args.defrost else "Off",
                "surfaceHeatVentLevels": {
                    "frontLeftSeat": "Off",
                    "frontRightSeat": "Off",
                    "rearLeftSeat": "Off",
                    "rearRightSeat": "Off",
                    "steeringWheel": "Off",
                },
            },
        },
    }

    try:
        user_info = await _fetch_user_info(client, include_phones=False)
        vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        preview = {
            "action": "create_departure_schedule",
            "vehicle": vehicle["name"],
            "vehicle_id": vehicle["id"],
            "schedule": schedule,
        }
        if not _require_confirm(args, preview):
            return

        resp = await client.create_departure_schedule(vehicle["id"], schedule)
        data = await resp.json()
        print(json.dumps({"vehicle": vehicle["name"], "response": data}, indent=2))
        created = (data.get("data") or {}).get("createDepartureSchedule") or {}
        if data.get("errors") or created.get("success") is not True:
            raise SystemExit(
                f"Error: Rivian rejected departure schedule creation for '{vehicle['name']}'."
            )
    finally:
        await client.close()


async def cmd_alias(args: argparse.Namespace) -> None:
    aliases = _load_aliases()
    if args.alias_action == "list":
        if not aliases:
            print("No vehicle aliases configured.")
            return
        for k, v in sorted(aliases.items()):
            print(f"  {k} -> {v}")
        return

    if args.alias_action == "remove":
        key = args.alias_name.strip().lower()
        if key not in aliases:
            raise SystemExit(f"Error: Alias '{key}' not found.")
        del aliases[key]
        _save_aliases(aliases)
        print(f"Removed alias '{key}'.")
        return

    if args.alias_action == "set":
        session = _load_session()
        client = _make_client(session)
        try:
            user_info = await _fetch_user_info(client, include_phones=False)
            vehicle = _resolve_vehicle(_extract_vehicles(user_info), args.vehicle, aliases)
        finally:
            await client.close()
        key = args.alias_name.strip().lower()
        aliases[key] = vehicle["id"]
        _save_aliases(aliases)
        print(f"Alias '{key}' -> {vehicle['name']} ({vehicle['id']}) saved.")


async def cmd_home(args: argparse.Namespace) -> None:
    if args.home_action == "show":
        home = _load_home()
        if not home:
            print("No home location configured.")
            return
        print(json.dumps(home, indent=2))
        return

    if args.home_action == "clear":
        if HOME_FILE.exists():
            HOME_FILE.unlink()
        print("Cleared saved home location.")
        return

    if args.home_action == "set":
        raw = args.location.strip()
        lat: float | None = None
        lng: float | None = None
        address = raw
        if "," in raw:
            parts = [p.strip() for p in raw.split(",", 1)]
            try:
                lat, lng = float(parts[0]), float(parts[1])
            except ValueError:
                lat, lng = None, None

        if lat is None or lng is None:
            session = _load_session()
            client = _make_client(session)
            try:
                # Bias search near first available vehicle GPS if possible
                bias_lat, bias_lng = 39.8, -98.6
                user_info = await _fetch_user_info(client, include_phones=False)
                vehicles = _extract_vehicles(user_info)
                for v in vehicles:
                    resp = await client.get_vehicle_state(v["id"], properties={"gnssLocation"})
                    data = await resp.json()
                    loc = ((data.get("data") or {}).get("vehicleState") or {}).get("gnssLocation") or {}
                    if loc.get("latitude") is not None and loc.get("longitude") is not None:
                        bias_lat, bias_lng = float(loc["latitude"]), float(loc["longitude"])
                        break
                results = await client.search_places(raw, bias_lat, bias_lng)
                if not results:
                    raise SystemExit(f"Error: Could not geocode home location '{raw}'.")
                top = results[0]
                loc_obj = top.get("location") or {}
                coord = loc_obj.get("coordinate") or {}
                lat = coord.get("latitude") if coord.get("latitude") is not None else loc_obj.get("latitude")
                lng = coord.get("longitude") if coord.get("longitude") is not None else loc_obj.get("longitude")
                if lat is None or lng is None:
                    raise SystemExit(f"Error: Rivian place search returned no coordinates for '{raw}': {json.dumps(top)}")
                address = loc_obj.get("formattedAddress") or top.get("name") or raw
            finally:
                await client.close()

        home_data = {
            "address": address,
            "latitude": float(lat),
            "longitude": float(lng),
            "radius_meters": float(args.radius_meters),
        }
        _save_home(home_data)
        print(json.dumps(home_data, indent=2))


def _add_confirm_flags(p: argparse.ArgumentParser, *, with_transport: bool = False) -> None:
    p.add_argument("--dry-run", action="store_true", help="Preview command without executing")
    p.add_argument("--confirm", action="store_true", help="Execute the command (required for write actions)")
    if with_transport:
        p.add_argument(
            "--transport",
            choices=["auto", "parallax", "legacy"],
            default="auto",
            help="Command transport (default: auto based on vehicle supportedFeatures)",
        )
        p.add_argument(
            "--wait",
            action="store_true",
            help="Wait up to 30s for vehicle command completion status",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rivian_cli.py",
        description="Monitor and control Rivian vehicles via Rivian GraphQL & Parallax APIs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for mode in ("discover", "capabilities", "diagnose", "trip-plan"):
        cmd = sub.add_parser(mode, help="Read available features, telemetry or estimated trip timing as JSON")
        cmd.add_argument("vehicle", **({} if mode == "trip-plan" else {"nargs": "?"}))
        cmd.add_argument("--json", action="store_true")
        cmd.add_argument("--record", action="store_true", help="Keep private trend samples for fresh observations")
        cmd.add_argument("--psi", action="store_true", help="Request tire pressures via subscription")
        cmd.add_argument("--input-kwh", type=float, help="Metered energy supplied since previous sample")
        cmd.add_argument("--max-age-minutes", type=int, default=60)
        if mode == "trip-plan":
            cmd.add_argument("--arrival", required=True, help="Flight arrival ISO time with UTC offset")
            cmd.add_argument("--timezone", help="Destination IANA time zone")
            cmd.add_argument("--airport", default=None, help="Destination airport IATA code or name")
            cmd.add_argument("--target", type=int, choices=range(50,101), default=85)
            cmd.add_argument("--cabin-f", type=int, choices=range(61,85), default=70)
            cmd.add_argument("--kw", type=float, help="Known effective charging power in kW")
            cmd.add_argument("--buffer-minutes", type=int, default=45)
            cmd.add_argument("--climate-minutes", type=int, default=20)
        cmd.set_defaults(func=cmd_discovery)

    # login
    p_login = sub.add_parser("login", help="Authenticate with Rivian account (supports MFA/OTP)")
    p_login.add_argument("--email", required=True, help="Rivian account email")
    p_login.add_argument("--password", help="Password (prefer interactive prompt or --password-stdin)")
    p_login.add_argument("--password-stdin", action="store_true", help="Read password from stdin")
    p_login.set_defaults(func=cmd_login)

    # verify-otp
    p_otp = sub.add_parser("verify-otp", help="Complete MFA login with 6-digit OTP code")
    p_otp.add_argument("code", help="6-digit OTP code from SMS or authenticator")
    p_otp.set_defaults(func=cmd_verify_otp)

    # check / vehicles
    p_check = sub.add_parser("check", help="Verify Rivian API connectivity and list vehicles")
    p_check.add_argument("--json", action="store_true", help="Output JSON")
    p_check.set_defaults(func=cmd_check)

    p_veh = sub.add_parser("vehicles", help="List vehicles on the account")
    p_veh.add_argument("--json", action="store_true", help="Output JSON")
    p_veh.set_defaults(func=cmd_vehicles)

    # status
    p_status = sub.add_parser("status", help="Show live SoC, charging, and climate status")
    p_status.add_argument("vehicle", nargs="?", help="Vehicle name, alias, model, VIN, or ID (omit for all)")
    p_status.add_argument("--unit", choices=["f", "c", "both"], default="f", help="Temperature unit (default: f)")
    p_status.add_argument("--log-health", action="store_true", help="Append HV battery health snapshot to history log")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.add_argument("--monitor", action="store_true", help="Add freshness, plug checks and planning advice")
    p_status.add_argument("--record", action="store_true", help="Record private observations and account membership")
    p_status.add_argument("--max-age-minutes", type=int, default=10)
    p_status.add_argument("--miles", type=float, help="Full planned driving including returns, zero only on verified no-trip days")
    p_status.add_argument("--forecast-f", type=float)
    p_status.add_argument("--available-minutes", type=float, help="Verified charging window")
    p_status.add_argument("--departure", help="Offset-aware departure time")
    p_status.add_argument("--calendar-file", help="Private gcalendar JSON for a single day")
    p_status.add_argument("--calendar-limit", type=int, default=50)
    p_status.add_argument("--day")
    p_status.add_argument("--timezone")
    p_status.add_argument("--fetched-at")
    p_status.add_argument("--event-key")
    p_status.add_argument("--revision")
    p_status.add_argument("--drive-minutes", type=float)
    p_status.set_defaults(func=cmd_status)

    # health
    p_health = sub.add_parser("health", help="Show battery, 12V, tire, fluid, and DTC health diagnostics")
    p_health.add_argument("vehicle", nargs="?", help="Vehicle name, alias, model, VIN, or ID (omit for all)")
    p_health.add_argument("--psi", action="store_true", help="Also subscribe briefly to fetch exact per-tire PSI")
    p_health.add_argument("--alerts-only", action="store_true", help="Only output vehicles with active health alerts")
    p_health.add_argument("--log-health", action="store_true", help="Append HV battery health snapshot to history log")
    p_health.add_argument("--json", action="store_true", help="Output JSON")
    p_health.set_defaults(func=cmd_health)

    # battery-history
    p_bhist = sub.add_parser("battery-history", help="Show logged HV battery capacity & health history over time")
    p_bhist.add_argument("vehicle", nargs="?", help="Filter by vehicle name, alias, model, VIN, or ID")
    p_bhist.add_argument("--limit", type=int, default=10, help="Number of recent entries per vehicle (default: 10)")
    p_bhist.add_argument("--json", action="store_true", help="Output JSON")
    p_bhist.set_defaults(func=cmd_battery_history)

    # charging-schedules
    p_cs = sub.add_parser("charging-schedules", help="List, delete, or clear charging schedules for a vehicle")
    p_cs.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    cs_mode = p_cs.add_mutually_exclusive_group()
    cs_mode.add_argument(
        "--clear",
        action="store_true",
        help="Remove all charging schedules (requires --confirm and --preview-id)",
    )
    cs_mode.add_argument(
        "--delete",
        nargs="+",
        type=int,
        metavar="INDEX",
        help="Remove 1-based schedule index(es) (requires --confirm and --preview-id)",
    )
    _add_confirm_flags(p_cs)
    p_cs.add_argument("--preview-id", help="Use the ID from the approved charging schedule preview")
    p_cs.add_argument("--json", action="store_true", help="Output JSON")
    p_cs.set_defaults(func=cmd_charging_schedules)

    # enroll-key
    p_enroll = sub.add_parser("enroll-key", help="Generate and enroll a phone key for signed vehicle commands")
    p_enroll.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_enroll.add_argument("--device-name", default="Antigravity Assistant", help="Key name shown in Rivian app/screen")
    p_enroll.add_argument("--device-type", default="iOS", help="Device type (default: iOS)")
    _add_confirm_flags(p_enroll)
    p_enroll.set_defaults(func=cmd_enroll_key)

    # pair-ble
    p_ble = sub.add_parser("pair-ble", help="Complete one-time local Bluetooth pairing for an enrolled key")
    p_ble.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_ble.set_defaults(func=cmd_pair_ble)

    # charge
    p_charge = sub.add_parser("charge", help="Control vehicle charging (start, stop, limit)")
    charge_sub = p_charge.add_subparsers(dest="charge_action", required=True)

    p_cs_start = charge_sub.add_parser("start", help="Start charging")
    p_cs_start.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    _add_confirm_flags(p_cs_start, with_transport=True)
    p_cs_start.set_defaults(func=cmd_charge)

    p_cs_stop = charge_sub.add_parser("stop", help="Stop charging")
    p_cs_stop.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    _add_confirm_flags(p_cs_stop, with_transport=True)
    p_cs_stop.set_defaults(func=cmd_charge)

    p_cs_limit = charge_sub.add_parser("limit", help="Set charge limit (50-100%%)")
    p_cs_limit.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_cs_limit.add_argument("percent", type=int, help="Target charge limit percentage (50-100)")
    _add_confirm_flags(p_cs_limit, with_transport=True)
    p_cs_limit.add_argument("--expected-limit", type=int)
    p_cs_limit.set_defaults(func=cmd_charge)

    # climate
    p_climate = sub.add_parser("climate", help="Control cabin pre-conditioning, target temp, and defrost")
    climate_sub = p_climate.add_subparsers(dest="climate_action", required=True)

    p_cl_on = climate_sub.add_parser("on", help="Enable cabin pre-conditioning")
    p_cl_on.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_cl_on.add_argument("--temp", help="Optional target temp (e.g. 70, 21, LO, HI)")
    p_cl_on.add_argument("--unit", choices=["f", "c"], default="f", help="Temperature unit (default: f)")
    p_cl_on.add_argument("--defrost", action="store_true", help="Also enable front defrost/defog")
    _add_confirm_flags(p_cl_on, with_transport=True)
    p_cl_on.add_argument("--action-key")
    p_cl_on.set_defaults(func=cmd_climate)

    p_cl_off = climate_sub.add_parser("off", help="Disable cabin pre-conditioning")
    p_cl_off.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    _add_confirm_flags(p_cl_off, with_transport=True)
    p_cl_off.set_defaults(func=cmd_climate)

    p_cl_temp = climate_sub.add_parser("temp", help="Set cabin pre-conditioning target temperature")
    p_cl_temp.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_cl_temp.add_argument("degrees", help="Target temperature (61-84°F / 16-29°C, or LO/HI)")
    p_cl_temp.add_argument("--unit", choices=["f", "c"], default="f", help="Temperature unit (default: f)")
    _add_confirm_flags(p_cl_temp, with_transport=True)
    p_cl_temp.set_defaults(func=cmd_climate)

    p_cl_defrost = climate_sub.add_parser("defrost", help="Toggle cabin defrost/defog")
    p_cl_defrost.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_cl_defrost.add_argument("state", choices=["on", "off"], help="Turn defrost on or off")
    _add_confirm_flags(p_cl_defrost, with_transport=True)
    p_cl_defrost.set_defaults(func=cmd_climate)

    # wake
    p_wake = sub.add_parser("wake", help="Wake a sleeping vehicle")
    p_wake.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    _add_confirm_flags(p_wake, with_transport=True)
    p_wake.set_defaults(func=cmd_wake)

    # send-location
    p_loc = sub.add_parser("send-location", help="Send a destination address or coordinates to vehicle navigation")
    p_loc.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_loc.add_argument("location", help="Address, place name, or 'lat,lng'")
    _add_confirm_flags(p_loc)
    p_loc.add_argument("--action-key")
    p_loc.set_defaults(func=cmd_send_location)

    # drive-time
    p_dt = sub.add_parser("drive-time", help="Estimate drive distance and duration from vehicle GPS to a destination")
    p_dt.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_dt.add_argument("destination", help="Address or place name")
    p_dt.add_argument("--json", action="store_true", help="Output JSON")
    p_dt.add_argument("--origin")
    p_dt.set_defaults(func=cmd_drive_time)

    # departure-schedule
    p_dep = sub.add_parser("departure-schedule", help="Manage cabin preconditioning departure schedules")
    dep_sub = p_dep.add_subparsers(dest="dep_action", required=True)
    p_dep_create = dep_sub.add_parser("create", help="Create a weekly departure schedule (works without phone key)")
    p_dep_create.add_argument("vehicle", help="Vehicle name, alias, model, VIN, or ID")
    p_dep_create.add_argument("--name", required=True, help="Schedule name (e.g. 'Morning Commute')")
    p_dep_create.add_argument("--days", required=True, help="Comma-separated days (e.g. Mon,Tue,Wed,Thu,Fri)")
    p_dep_create.add_argument("--time", required=True, help="Departure time in 24h HH:MM (local to vehicle)")
    p_dep_create.add_argument("--temp", default="70", help="Target cabin temp (default: 70°F)")
    p_dep_create.add_argument("--unit", choices=["f", "c"], default="f", help="Temperature unit (default: f)")
    p_dep_create.add_argument("--defrost", action="store_true", help="Enable front defrost/defog")
    p_dep_create.add_argument(
        "--override-charge-schedule",
        action="store_true",
        help="Allow preconditioning to override active charging schedule",
    )
    _add_confirm_flags(p_dep_create)
    p_dep_create.set_defaults(func=cmd_departure_schedule_create)

    # alias
    p_alias = sub.add_parser("alias", help="Manage friendly nicknames for your vehicles")
    alias_sub = p_alias.add_subparsers(dest="alias_action", required=True)

    p_al_list = alias_sub.add_parser("list", help="List configured aliases")
    p_al_list.set_defaults(func=cmd_alias)

    p_al_set = alias_sub.add_parser("set", help="Set an alias for a vehicle")
    p_al_set.add_argument("alias_name", help="Short nickname (e.g. r1s, truck, blue)")
    p_al_set.add_argument("vehicle", help="Vehicle name, model, VIN, or ID")
    p_al_set.set_defaults(func=cmd_alias)

    p_al_rm = alias_sub.add_parser("remove", help="Remove an alias")
    p_al_rm.add_argument("alias_name", help="Alias to remove")
    p_al_rm.set_defaults(func=cmd_alias)

    # home
    p_home = sub.add_parser("home", help="Manage saved Home location for is_home detection in status")
    home_sub = p_home.add_subparsers(dest="home_action", required=True)

    p_home_show = home_sub.add_parser("show", help="Show saved Home location")
    p_home_show.set_defaults(func=cmd_home)

    p_home_set = home_sub.add_parser("set", help="Set Home location by street address or 'lat,lng'")
    p_home_set.add_argument("location", help="Street address or 'lat,lng'")
    p_home_set.add_argument("--radius-meters", type=float, default=150.0, help="Geofence radius in meters (default: 150)")
    p_home_set.set_defaults(func=cmd_home)

    p_home_clear = home_sub.add_parser("clear", help="Clear saved Home location")
    p_home_clear.set_defaults(func=cmd_home)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        asyncio.run(args.func(args))
    except RivianUnauthenticated as exc:
        raise SystemExit(
            f"Error: Rivian session expired or unauthenticated ({exc}). Re-run `login --email <email>`."
        ) from exc
    except RivianApiException as exc:
        raise SystemExit(f"Rivian API error: {exc}") from exc


if __name__ == "__main__":
    main()
