# Rivian Antigravity Skill

An unofficial [Antigravity](https://antigravity.google) skill for monitoring and controlling multiple Rivian vehicles (R1S, R1T, R2) via the Rivian GraphQL & Parallax APIs, with strict write confirmations, vehicle health diagnostics, and optional Google Calendar trip/return-flight prep workflows.

> **Disclaimer:** This project is unofficial and is not affiliated with, endorsed by, or supported by Rivian Automotive, LLC. It is built on top of [`rivian-python-client`](https://github.com/bretterer/rivian-python-client). Use at your own risk.

## Capabilities

### Multi-Vehicle Support & Disambiguation
- Manage multiple Rivians on the same account (R1S, R1T, R2) with friendly nicknames/aliases (`alias set r1s "<name-or-vin>"`).
- Strict disambiguation: when a command targets a vehicle and you don't specify which one, the skill checks your fleet and asks before taking action.

### Live Telemetry & Monitoring *(Read-Only, No Phone Key Required)*
- State of charge (SoC), charge limit, estimated range (mi/km), and plugged-in status
- Charging state, charger status, charge port state, and time remaining to target
- Cabin interior temperature, target climate temperature, pre-conditioning status/type, front defrost/defog, pet mode, and steering wheel heat
- Cloud online/offline status, last sync time, power state, gear, drive mode, odometer, 12V battery health, and current/available OTA versions
- Optional `is_home` geofence detection and distance from home (`home set`)

### Vehicle Health Diagnostics & HV Battery History *(Read-Only, No Phone Key Required)*
- High-voltage (HV) battery pack capacity (kWh), cell type, thermal event flags, cold-weather regen/accel limits, and charger derate status
- 12V battery health, brake fluid low, and wiper fluid state
- Per-tire pressure status, plus optional exact per-tire PSI via WebSocket subscription (`--psi`)
- Hardware diagnostic trouble codes (BTM modules), window calibration status, alarm/service mode flags, and OTA update alerts (`--alerts-only`)
- Local HV battery capacity & health trend logging (`--log-health` appends to `~/.config/rivian/battery_health_history.jsonl`, viewable with `battery-history`)

### Remote Charging & Climate Control *(Requires One-Time Phone Key + BLE Pairing)*
- **Charging**: set charge limit (`50–100%`), start charging, or stop charging
- **Climate**: enable/disable cabin pre-conditioning, set target temperature (`61–84°F` / `16–29°C`, `LO`, or `HI`), and toggle front defrost/defog
- **Wake**: wake a sleeping vehicle
- **Automatic Transport Routing**: automatically uses protobuf-encoded **Parallax** commands (`sendParallaxPayload`) when a vehicle advertises `PVS_ENRG_CMD` / `PVS_COMF_CMD` support, and falls back to legacy `sendVehicleCommand` otherwise. Pass `--wait` to stream command completion status over WebSocket.

### Navigation, Drive Time & Schedules *(No Phone Key Required)*
- **`drive-time`**: estimate driving distance and duration from a vehicle's current GPS location to any address or place name
- **`send-location`**: send an address, place name, or `lat,lng` directly to the vehicle's navigation screen
- **`charging-schedules`**: inspect configured charging schedules
- **`departure-schedule create`**: create recurring weekly cabin pre-conditioning departure schedules (with optional defrost and charge-schedule override)

### Optional Google Calendar Workflows (`gcalendar`)
When paired with the Google Calendar plugin, the skill supports:
- **Evening Trip-Prep**: check tomorrow's calendar for long drives or early departures, compare SoC/limit/plugged-in status, and propose raising the charge limit if needed
- **Pre-Departure Conditioning**: 15–20 minutes before calendar events with a physical location, offer to pre-condition the cabin and send the destination to navigation
- **Adaptive Return Flight Prep** ([`references/return-flight-prep.md`](./references/return-flight-prep.md)): auto-detect your return flight's destination airport and parked Rivian, check live flight status at T−60 and T−30 minutes (rescheduling timers automatically if delayed or early), optionally bump the charge limit if plugged in, and start cabin pre-conditioning at T−20 minutes before arrival
- **Quiet-on-Success Automations**: designed to alert only on actionable issues (e.g., unplugged/low SoC, health alerts, or failed commands)

### Safety & Privacy Guardrails
- **Read-only by default**: monitoring, health, drive-time, and schedule reads run without confirmation.
- **Explicit confirmation for every write**: `charge`, `climate`, `wake`, `enroll-key`, `departure-schedule`, and `send-location` support `--dry-run` previews and require `--confirm` after your approval.
- **Local-only credential storage**: session tokens, private keys, aliases, home coordinates, and battery logs live in `~/.config/rivian/` (`chmod 700` directory, `chmod 600` files) and are never printed to stdout.

---

## Detailed Setup Guide

### Prerequisites
- **Antigravity** installed and configured
- **Python 3.10+** (with `venv` and `pip`)
- A **Rivian account** (MFA/OTP supported)
- **Bluetooth** on your computer *(only needed once per vehicle if you want to pair a phone key for signed remote commands like `charge`, `climate`, and `wake`)*
- *(Optional)* **Google Calendar plugin** (`gcalendar`) for trip-prep and return-flight routines

### Step 1: Clone the Repository
**In Antigravity (conversational):**
> *"Clone `https://github.com/dustinhess/rivian_antigravity_skill.git` into `~/.gemini/config/skills/rivian`, create a Python `.venv` inside it, and install `requirements.txt`."*

*(Antigravity can handle both Steps 1 and 2 for you in a single prompt.)*

**Or via terminal:**
Clone directly into Antigravity's global skills directory so it is automatically discovered across all workspaces:

```bash
git clone https://github.com/dustinhess/rivian_antigravity_skill.git ~/.gemini/config/skills/rivian
```

*(Alternatively, to install only for a single project workspace, clone into `.agents/skills/rivian` inside that repo.)*

To update later:

```bash
git -C ~/.gemini/config/skills/rivian pull
```

### Step 2: Create a Virtual Environment & Install Dependencies
If you didn't have Antigravity do this in Step 1, install `rivian-python-client[ble]` (including `bleak` for optional BLE pairing) and `aiohttp` into `.venv`:

```bash
python3 -m venv ~/.gemini/config/skills/rivian/.venv
~/.gemini/config/skills/rivian/.venv/bin/pip install -r ~/.gemini/config/skills/rivian/requirements.txt
```

### Step 3: Authenticate with Your Rivian Account
Run login directly in **your own terminal** so your password is never typed or echoed into chat history:

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py login --email "you@example.com"
```

If MFA / OTP is enabled on your Rivian account, complete verification with your 6-digit code in your terminal **or** in Antigravity chat (*"Complete my Rivian OTP verification with code 123456"*):

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py verify-otp 123456
```

This saves your session tokens locally in `~/.config/rivian/session.json` (`chmod 600`).

### Step 4: Verify Vehicles, Set Aliases & Optional Home Geofence
**In Antigravity (conversational):**
- *"Check my Rivian connection and list my vehicles."*
- *"Set alias `r1s` for my R1S and `r1t` for my R1T."*
- *"Set my Rivian home location to 123 Main St, City, ST."*

**Or via terminal:**
Confirm API access and list the vehicles on your account:

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py check
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py status
```

Set friendly short aliases for each vehicle (useful in both chat and CLI):

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py alias set r1s "<vehicle-name-or-vin>"
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py alias set r1t "<vehicle-name-or-vin>"
```

Optionally configure a Home geofence (street address or `"lat,lng"`) so `status --json` reports `is_home` and `distance_from_home_miles`:

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py home set "123 Main St, City, ST"
```

At this point, **all read-only commands, `drive-time`, `send-location`, and `departure-schedule create` work immediately**.

### Step 5: *(Optional)* Enroll & BLE-Pair a Phone Key for Signed Remote Commands
Direct remote commands (`charge`, `climate`, and `wake`) require one enrolled phone key per vehicle:

**In Antigravity (conversational):**
1. *"Enroll a phone key for my R1S named 'Antigravity Assistant'."* *(Approve the confirmation preview.)*
2. Sit inside or next to the vehicle, open **Drivers & Keys** on the Rivian touchscreen, select **Antigravity Assistant**, and tap **Set Up**.
3. *"Pair the Rivian phone key over Bluetooth for my R1S."*
4. *"Verify my Rivian key status and run a dry-run of climate on at 70°F for my R1S."*

**Or via terminal:**
1. **Enroll a key** (repeat for each vehicle you want to control):
   ```bash
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py enroll-key "<vehicle>" --device-name "Antigravity Assistant" --confirm
   ```
   This generates a local `secp256r1` ECDH keypair, registers the public key with Rivian, and stores the private key in `~/.config/rivian/keys.json` (`chmod 600`).

2. **Complete one-time BLE pairing** while sitting inside or next to the vehicle:
   - On the Rivian touchscreen, open **Drivers & Keys**, select the newly added **Antigravity Assistant** key, and tap **Set Up**.
   - Run:
     ```bash
     ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py pair-ble "<vehicle>"
     ```
   Once paired over BLE, all future commands work over the cloud from anywhere without Bluetooth.

3. **Verify pairing & run a safe dry-run**:
   ```bash
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py check
   ~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py climate on "<vehicle>" --temp 70 --dry-run
   ```
   `check` should now report `Key: enrolled + BLE paired` for that vehicle.

### Step 6: Start Using It in Antigravity
Once installed, ask Antigravity naturally, for example:
- *"Check the battery and charging status of my Rivians."*
- *"Run a health check with tire PSI on all my Rivians."*
- *"Show me the HV battery capacity trend for my R1S."*
- *"How far is the airport from my R1T?"*
- *"Set my R1S charge limit to 85%."* *(Antigravity will preview and ask for confirmation first.)*
- *"Pre-condition my R1T to 72°F with defrost on."* *(Preview + confirmation first.)*
- *"Send '100 Main St, Chicago, IL' to my R1S navigation."*
- *"Create a weekday 7:30 AM departure schedule at 70°F for my R1S."*
- *"Prep my Rivian for my return flight."* *(Uses `gcalendar` + live flight checks.)*

---

## CLI Subcommand Reference

| Subcommand | Phone Key? | Write Confirmation? | Description |
| :--- | :---: | :---: | :--- |
| `login --email <email>` | No | — | Authenticate with Rivian account (supports MFA/OTP) |
| `verify-otp <code>` | No | — | Complete MFA login with 6-digit OTP code |
| `check` / `vehicles` | No | — | Verify session, key/BLE status, Parallax flags, and aliases |
| `status [vehicle]` | No | — | Live SoC, range, charging, climate, OTA (`--json`, `--unit`, `--log-health`) |
| `health [vehicle]` | No | — | HV/12V battery, tires (`--psi`), fluids, DTCs, OTAs (`--alerts-only`, `--log-health`, `--json`) |
| `battery-history [vehicle]` | No | — | View HV battery capacity & health trend (`--limit`, `--json`) |
| `drive-time <vehicle> <dest>` | No | — | Estimate distance and duration from current GPS (`--json`) |
| `charging-schedules <vehicle>` | No | — | List configured charging schedules (`--json`) |
| `alias list\|set\|remove` | No | — | Manage friendly vehicle nicknames |
| `home show\|set\|clear` | No | — | Manage optional Home geofence for `is_home` |
| `send-location <vehicle> <dest>` | No | `--confirm` | Send an address, place name, or `lat,lng` to vehicle navigation |
| `departure-schedule create <vehicle> ...` | No | `--confirm` | Create a recurring weekly cabin pre-conditioning schedule |
| `enroll-key <vehicle>` | No | `--confirm` | Generate & register a local ECDH phone key for signed commands |
| `pair-ble <vehicle>` | — | — | One-time local Bluetooth pairing for an enrolled key |
| `charge limit\|start\|stop <vehicle>` | Yes | `--confirm` | Set charge limit (`50–100%`) or start/stop charging (`--dry-run`, `--wait`) |
| `climate on\|off\|temp\|defrost <vehicle>` | Yes | `--confirm` | Control cabin pre-conditioning, target temp, or defrost (`--dry-run`, `--wait`) |
| `wake <vehicle>` | Yes | `--confirm` | Wake a sleeping vehicle (`--dry-run`, `--wait`) |

For API endpoints, Parallax vs. legacy command mapping, and advanced details, see [`references/api_reference.md`](./references/api_reference.md).

---

## Troubleshooting & Configuration

- **Custom config directory**: Set the `RIVIAN_CONFIG_DIR` environment variable to store `session.json`, `keys.json`, `aliases.json`, `home.json`, and `battery_health_history.jsonl` somewhere other than `~/.config/rivian/`.
- **Session expired (`RivianUnauthenticated`)**: Re-run `login --email <email>` and `verify-otp <code>` in your terminal.
- **Phone key limit reached (`RivianPhoneLimitReachedError`)**: Remove an unused phone key in the Rivian mobile app before running `enroll-key`.
- **BLE pairing fails on macOS**: Grant Bluetooth permission to your terminal application in *System Settings → Privacy & Security → Bluetooth*, and ensure **Set Up** is active on the vehicle touchscreen.
- **Command accepted but vehicle doesn't act**: Verify `check` shows `enrolled + BLE paired`, re-run with `--wait` to inspect command status, and verify the vehicle is plugged in before `charge start`.
- **Rate limits & timeouts**: Avoid tight polling loops. The CLI bounds HTTP requests with a 25s timeout and retries idempotent reads once on transient network errors.

## License

MIT — see [LICENSE](./LICENSE).
