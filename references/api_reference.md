# Rivian API & CLI Reference

This skill uses `rivian-python-client` (`2.6.0+`) installed in `~/.gemini/config/skills/rivian/.venv`.

## Endpoints & Protocols

- **GraphQL Gateway**: `https://rivian.com/api/gql/gateway/graphql` (auth, user info, vehicles, vehicle state, legacy commands, Parallax command mutations, charging & departure schedules, navigation)
- **GraphQL Charging**: `https://rivian.com/api/gql/chrg/user/graphql` (registered Rivian wallboxes)
- **GraphQL Subscriptions (WebSocket)**: `wss://api.rivian.com/gql-consumer-subscriptions/graphql` (real-time vehicle state & Parallax command completion tracking)

## Command Dispatch (Parallax vs. Legacy)

Rivian vehicles gradually migrated remote commands from legacy `sendVehicleCommand` to protobuf-encoded **Parallax** commands (`sendParallaxPayload`).

`rivian_cli.py` checks each vehicle's `supportedFeatures` returned by `get_user_information`:

| Domain | Feature Flag | Commands | Parallax RVM |
| :--- | :--- | :--- | :--- |
| Charging | `PVS_ENRG_CMD` | `START_CHARGING`, `STOP_CHARGING`, `CHARGING_LIMITS` | `charging.session.*` / `SET_CHARGE_LIMIT_RVM` |
| Comfort / Climate | `PVS_COMF_CMD` | `VEHICLE_CABIN_PRECONDITION_ENABLE`, `VEHICLE_CABIN_PRECONDITION_DISABLE`, `CABIN_PRECONDITIONING_SET_TEMP`, `CABIN_HVAC_DEFROST_DEFOG` | `comfort.cabin.*` |
| Body / Security | `PVS_BD_CMD` / `PVS_SEC_CMD` | Closures, locks, and security commands (supported by Parallax, not exposed by default CLI write surface) | `body.*` / `security.*` |
| Wake | *(none)* | `WAKE_VEHICLE` | Always legacy `sendVehicleCommand` |

- When the vehicle reports `status == "AVAILABLE"` for a command's feature flag, `--transport auto` (the default) uses `send_parallax_command`.
- Otherwise, it falls back to `send_vehicle_command`.
- You can override this with `--transport parallax` or `--transport legacy` for debugging.
- Note: Parallax commands automatically set `requiresWakeup: true`, so waking a sleeping vehicle first is usually unnecessary.

## Value Constraints

- **Charge limit (`SOC_limit`)**: integer `50`–`100` (%).
- **Pre-conditioning temperature (`HVAC_set_temp`)**: `16.0`–`29.0` °C (≈ `61`–`84` °F) in 0.5 °C steps, or `0` (`LO`) / `63.5` (`HI`). The CLI defaults to `°F` and converts to `°C` automatically.
- **Defrost/Defog (`level`)**: `0` (off) or `1` (on).

## Phone Key Enrollment & BLE Pairing

1. `enroll-key` generates a local `secp256r1` ECDH keypair (`rivian.utils.generate_key_pair`), registers the public key via `EnrollPhone`, and stores the private key + `vas_phone_id` + `identity_id` + `vehicle_public_key` in `~/.config/rivian/keys.json` (`chmod 600`).
2. Each Rivian vehicle has its own key entry in `keys.json` keyed by `vehicle_id`.
3. Rivian vehicles require a one-time local BLE handshake (`pair-ble`, using `rivian.ble.pair_phone` via `bleak`) while near the vehicle with **Set Up** selected on the vehicle touchscreen for that key. Once paired, all commands work over the cloud without Bluetooth.
4. **Commands that do NOT require an enrolled phone key**:
   - `check`, `vehicles`, `status`, `health`, `drive-time`, `charging-schedules`
   - `send-location` (`parseAndShareLocationToVehicle`)
   - `departure-schedule create` (`createDepartureSchedule` — preconditions cabin ahead of departure time)

## Troubleshooting

- **Session expired (`RivianUnauthenticated`)**: Re-run `login --email <email>` and `verify-otp <code>`.
- **Command accepted but vehicle doesn't act**:
  - Verify the vehicle's key has completed one-time BLE pairing (`check` shows `enrolled + BLE paired`).
  - Pass `--wait` to see the vehicle's command progress/error response.
  - Check `chargerState` / `chargePortState` before `charge start` (the vehicle must be plugged in to start charging).
- **Phone key limit reached (`RivianPhoneLimitReachedError`)**: Remove an unused phone key in the Rivian mobile app before enrolling a new one.
- **Rate limits & timeouts**: Rivian throttles aggressive GraphQL polling (`RivianApiRateLimitError`) and backs off rapid WebSocket reconnects (`WebSocketMonitor`). Avoid tight polling loops. `rivian_cli.py` bounds HTTP requests with `aiohttp.ClientTimeout(total=25, connect=10, sock_read=20)` and retries idempotent reads once on transient errors (such as connections interrupted by macOS sleep).


## One-Time Setup

Run `rivian_cli.py` using `~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py`:

1. **Authenticate (Rivian Account + MFA/OTP)** — Have the user run this in their terminal so their password is never echoed into chat logs:
   ```bash
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py login --email "<rivian-email>"
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py verify-otp <6-digit-code>
   ```
2. **Verify Vehicles & Set Friendly Aliases**:
   ```bash
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py check
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py alias set r1s "<vehicle-name-or-vin>"
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py alias set r1t "<vehicle-name-or-vin>"
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py alias set r2 "<vehicle-name-or-vin>"
   ```
3. **Enroll & Pair a Phone Key (Required Once Per Vehicle for Signed Commands)**:
   - Monitoring (`status`), `send-location`, and `departure-schedule create` work immediately after login. Direct remote commands (`charge`, `climate`, `wake`) require an enrolled key per vehicle:
   ```bash
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py enroll-key "<vehicle>" --device-name "Antigravity Assistant" --confirm
   # Install optional bleak dependency once if needed, then pair over BLE near the vehicle with "Set Up" tapped on touchscreen:
   ~/.gemini/config/skills/rivian/.venv/bin/pip install "rivian-python-client[ble]"
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py pair-ble "<vehicle>"
   ```
