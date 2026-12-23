# Rivian Antigravity Skill

An unofficial [Antigravity](https://antigravity.google) skill for monitoring and controlling multiple Rivian vehicles (R1S, R1T, R2) via the Rivian GraphQL & Parallax APIs, with strict write confirmations, vehicle health diagnostics, and optional Google Calendar trip/return-flight prep workflows.

> **Disclaimer:** This project is unofficial and is not affiliated with, endorsed by, or supported by Rivian Automotive, LLC. It is built on top of [`rivian-python-client`](https://github.com/bretterer/rivian-python-client). Use at your own risk.

## Capabilities

### Multi-Vehicle Support & Disambiguation
- Manage multiple Rivians on the same account (R1S, R1T, R2) with friendly nicknames/aliases (e.g., `r1s`, `r1t`, `r2`).
- Strict disambiguation: when a request targets a vehicle and you don't specify which one, Antigravity checks your fleet and asks before taking action.

### Live Telemetry & Monitoring *(Read-Only, No Phone Key Required)*
- State of charge (SoC), charge limit, estimated range (mi/km), and plugged-in status
- Charging state, charger status, charge port state, and time remaining to target
- Cabin interior temperature, target climate temperature, pre-conditioning status/type, front defrost/defog, pet mode, and steering wheel heat
- Cloud online/offline status, last sync time, power state, gear, drive mode, odometer, 12V battery health, and current/available OTA versions
- Optional `is_home` geofence detection and distance from home

### Vehicle Health Diagnostics & HV Battery History *(Read-Only, No Phone Key Required)*
- High-voltage (HV) battery pack capacity (kWh), cell type, thermal event flags, cold-weather regen/accel limits, and charger derate status
- 12V battery health, brake fluid low, and wiper fluid state
- Per-tire pressure status, plus optional exact per-tire PSI via WebSocket subscription
- Hardware diagnostic trouble codes (BTM modules), window calibration status, alarm/service mode flags, and OTA update alerts
- Local HV battery capacity & health trend logging (`~/.config/rivian/battery_health_history.jsonl`)

### Capability & Telemetry Discovery *(Read-Only, No Phone Key Required)*
- **Capability inspection** (`capabilities --json`): inspect advertised vehicle features, Parallax vs. legacy command routes, and key/BLE status
- **Telemetry discovery** (`discover [vehicle] --json`): compare queryable client properties with returned values and timestamps (excluding GPS, keys, and credentials)

### Diagnostics & Private Trend Analytics *(Read-Only, No Phone Key Required)*
- **Freshness & trend diagnostics** (`diagnose [vehicle] --psi --json`): checks active alerts, telemetry freshness, HV battery capacity deltas, unplugged parked-loss baselines and anomaly detection, per-tire PSI drift vs. peer tires, observed charging kW, and metered charging efficiency (`--input-kwh`)
- **Optional private observation history** (`--record`): retains up to 365 private observations per vehicle (without GPS or VIN) in `~/.config/rivian/observations-<hash>.json`

### Read-Only Return-Flight Trip Planner *(No Phone Key Required)*
- **DST-aware trip planning** (`trip-plan`): computes charging start time, flight check-in windows, and cabin pre-conditioning time in destination local time, using vehicle ETA, recent observed charging rate, supplied `--kw`, or a clearly labeled 4 kW fallback

### Remote Charging & Climate Control *(Requires One-Time Phone Key + BLE Pairing)*
- **Charging**: set charge limit (`50–100%`), start charging, or stop charging
- **Climate**: enable/disable cabin pre-conditioning, set target temperature (`61–84°F` / `16–29°C`, `LO`, or `HI`), and toggle front defrost/defog
- **Wake**: wake a sleeping vehicle
- **Automatic Transport Routing**: automatically uses protobuf-encoded **Parallax** commands (`sendParallaxPayload`) when a vehicle advertises `PVS_ENRG_CMD` / `PVS_COMF_CMD` support, and falls back to legacy `sendVehicleCommand` otherwise, with live command completion tracking.

### Navigation, Drive Time & Schedules *(No Phone Key Required)*
- **Drive-time estimates**: distance and duration from a vehicle's current GPS location to any address or place name
- **Send to navigation**: push an address, place name, or `lat,lng` directly to the vehicle's navigation screen
- **Charging schedules**: inspect configured charging schedules
- **Departure schedules**: create recurring weekly cabin pre-conditioning schedules (with optional defrost and charge-schedule override)

### Optional Google Calendar Workflows (`gcalendar`)
When paired with the Google Calendar plugin, the skill supports:
- **Evening Trip-Prep**: check tomorrow's calendar for long drives or early departures, compare SoC/limit/plugged-in status, and propose raising the charge limit if needed
- **Pre-Departure Conditioning**: 15–20 minutes before calendar events with a physical location, offer to pre-condition the cabin and send the destination to navigation
- **Adaptive Return Flight Prep** ([`references/return-flight-prep.md`](./references/return-flight-prep.md)): auto-detect your return flight's destination airport and parked Rivian, check live flight status at T−60 and T−30 minutes (rescheduling timers automatically if delayed or early), optionally bump the charge limit if plugged in, and start cabin pre-conditioning at T−20 minutes before arrival
- **Quiet-on-Success Automations**: designed to alert only on actionable issues (e.g., unplugged/low SoC, health alerts, or failed commands)

### Safety & Privacy Guardrails
- **Read-only by default**: monitoring, health, drive-time, and schedule reads run without confirmation.
- **Explicit confirmation for every write**: charging, climate, wake, key enrollment, departure schedules, and navigation writes preview first and require your approval before executing.
- **Local-only credential storage**: session tokens, private keys, aliases, home coordinates, and battery logs live in `~/.config/rivian/` (`chmod 700` directory, `chmod 600` files) and are never printed to stdout.

---

## Setup Guide

### Prerequisites
- **Antigravity** installed and configured
- **Python 3.10+** (with `venv` and `pip`)
- A **Rivian account** (MFA/OTP supported)
- **Bluetooth** on your computer *(only needed once per vehicle if you want to pair a phone key for signed remote commands like charging, climate, and wake)*
- *(Optional)* **Google Calendar plugin** (`gcalendar`) for trip-prep and return-flight routines

### Step 1: Pull Down the Skill
Run this one command in your terminal to clone the skill into Antigravity's global skills directory so it is automatically discovered across all workspaces:

```bash
git clone https://github.com/dustinhess/rivian_antigravity_skill.git ~/.agents/skills/rivian
```

*(Using `~/.agents/skills/rivian` makes the skill available across Antigravity, Claude Code, and Codex. Alternatively, to install only for a single project workspace, clone into `.agents/skills/rivian` inside that repo.)*

To update later:

```bash
git -C ~/.agents/skills/rivian pull
```

From here on, setup and day-to-day operation happen right inside **Antigravity**.

### Step 2: Install Dependencies (in Antigravity)
Ask Antigravity:

> *"Set up the Python virtual environment for my new Rivian skill at `~/.agents/skills/rivian` and install `requirements.txt`."*

Antigravity will create `.venv` and install `rivian-python-client[ble]` (including `bleak` for optional Bluetooth pairing) and `aiohttp`.

### Step 3: Sign In to Rivian (in Antigravity)
Ask Antigravity:

> *"Help me sign in to my Rivian account (`you@example.com`)."*

Because your password should **never** be typed into chat history, Antigravity will give you a one-line login command to run in your own terminal so you can enter your password at a hidden prompt.

If MFA / OTP is enabled on your account, you can finish verification right inside Antigravity chat:

> *"Verify my Rivian OTP code: 123456"*

This saves your session tokens locally in `~/.config/rivian/session.json` (`chmod 600`).

### Step 4: Verify Vehicles, Set Aliases & Home Location (in Antigravity)
Ask Antigravity:

- *"Check my Rivian connection and list my vehicles."*
- *"Set alias `r1s` for my R1S and `r1t` for my R1T."*
- *"Set my Rivian home location to 123 Main St, City, ST."* *(optional — enables `is_home` detection and distance from home)*

At this point, **all read-only monitoring, health diagnostics, drive-time estimates, sending locations to navigation, and creating departure schedules work immediately**.

### Step 5: *(Optional)* Enroll & BLE-Pair a Phone Key (in Antigravity)
Direct remote commands (**charging**, **climate**, and **wake**) require one enrolled phone key per vehicle:

1. Ask Antigravity:
   > *"Enroll a phone key for my R1S named 'Antigravity Assistant'."*

   Review the preview and confirm. This generates a local `secp256r1` ECDH keypair, registers the public key with Rivian, and saves the private key in `~/.config/rivian/keys.json` (`chmod 600`).

2. Sit inside or next to the vehicle. On the Rivian touchscreen, open **Drivers & Keys**, select **Antigravity Assistant**, and tap **Set Up**.

3. Ask Antigravity:
   > *"Pair the Rivian phone key over Bluetooth for my R1S."*

   Once paired over BLE, all future commands work over the cloud from anywhere without Bluetooth.

4. Verify with Antigravity:
   > *"Check my Rivian key status and run a dry-run of climate on at 70°F for my R1S."*

   Your vehicle should show **enrolled + BLE paired**.

---

## Operating Your Rivians in Antigravity

Just talk to Antigravity naturally — it will automatically activate the Rivian skill, handle disambiguation if you have multiple vehicles, and preview/ask for confirmation before any write action.

### Live Status & Monitoring
- *"Check the battery and charging status of my Rivians."*
- *"Is my R1S plugged in and at home?"*
- *"How much time is left on my R1T's charge?"*

### Health Diagnostics & HV Battery Trends
- *"Run a health check with exact tire PSI on all my Rivians."*
- *"Check if any of my Rivians have active health alerts or OTA updates."*
- *"Log a battery health snapshot and show me the HV capacity trend for my R1S."*
- *"Show the advertised capabilities and telemetry coverage for my R1S."*
- *"Run diagnostics with tire PSI on my R1T and record this observation for trend tracking."*

### Charging & Climate Control *(preview + confirmation required)*
- *"Set my R1S charge limit to 85%."*
- *"Start charging my R1T."* / *"Stop charging my R1S."*
- *"Pre-condition my R1T to 72°F with front defrost on."*
- *"Turn off climate pre-conditioning on my R1S."*
- *"Wake my R1S."*

### Navigation, Drive Time & Schedules
- *"How far is the airport from my R1T?"*
- *"Send '100 Main St, Chicago, IL' to my R1S navigation."*
- *"Show the charging schedules for my R1S."*
- *"Create a weekday 7:30 AM departure schedule at 70°F for my R1S."*

### Google Calendar & Return-Flight Prep *(with `gcalendar`)*
- *"Check tomorrow's calendar and let me know if either Rivian needs a higher charge limit."*
- *"I'm heading out in 20 minutes to my next meeting — warm up my R1S and send the address to navigation."*
- *"Prep my Rivian for my return flight."* *(Auto-detects the destination airport and parked Rivian, computes a DST-aware `trip-plan`, monitors live flight timing at T−60 and T−30, and pre-conditions at T−20.)*
- *"Build a read-only return-flight trip plan for my R1S arriving at ORD at 7:15 PM."*

---

## Troubleshooting & Configuration

- **Custom config directory**: Set the `RIVIAN_CONFIG_DIR` environment variable to store `session.json`, `keys.json`, `aliases.json`, `home.json`, and `battery_health_history.jsonl` somewhere other than `~/.config/rivian/`.
- **Session expired (`RivianUnauthenticated`)**: Ask Antigravity *"Help me re-authenticate with Rivian"* and re-run the login + OTP flow.
- **Phone key limit reached (`RivianPhoneLimitReachedError`)**: Remove an unused phone key in the Rivian mobile app before enrolling a new one.
- **BLE pairing fails on macOS**: Grant Bluetooth permission to your terminal application in *System Settings → Privacy & Security → Bluetooth*, and ensure **Set Up** is active on the vehicle touchscreen.
- **Command accepted but vehicle doesn't act**: Ask Antigravity to verify key status (`enrolled + BLE paired`), check whether the vehicle is plugged in (for `charge start`), and inspect command status.
- **Rate limits & timeouts**: Avoid tight polling loops. The CLI bounds HTTP requests with a 25s timeout and retries idempotent reads once on transient network errors.

---

<details>
<summary><strong>Advanced: Direct CLI Subcommand Reference</strong></summary>

The skill invokes `~/.agents/skills/rivian/.venv/bin/python3 ~/.agents/skills/rivian/scripts/rivian_cli.py <subcommand>`.

| Subcommand | Phone Key? | Write Confirmation? | Description |
| :--- | :---: | :---: | :--- |
| `login --email <email>` | No | — | Authenticate with Rivian account (supports MFA/OTP) |
| `verify-otp <code>` | No | — | Complete MFA login with 6-digit OTP code |
| `check` / `vehicles` | No | — | Verify session, key/BLE status, Parallax flags, and aliases |
| `status [vehicle]` | No | — | Live SoC, range, charging, climate, OTA (`--json`, `--unit`, `--log-health`) |
| `health [vehicle]` | No | — | HV/12V battery, tires (`--psi`), fluids, DTCs, OTAs (`--alerts-only`, `--log-health`, `--json`) |
| `battery-history [vehicle]` | No | — | View HV battery capacity & health trend (`--limit`, `--json`) |
| `capabilities [vehicle]` | No | — | Inspect advertised features, command routes, and key/BLE status (`--json`) |
| `discover [vehicle]` | No | — | Inventory queryable client properties and timestamps without GPS/keys (`--json`) |
| `diagnose [vehicle]` | No | — | Check alerts, freshness, and trends (`--psi`, `--record`, `--input-kwh`, `--json`) |
| `trip-plan <vehicle> --arrival <ISO>` | No | — | Read-only DST-aware charge, check-in, and pre-conditioning planner (`--airport`, `--timezone`, `--target`, `--cabin-f`, `--kw`, `--buffer-minutes`, `--climate-minutes`) |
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

</details>

## Versioning

Releases follow `YYYY.MM.DD.N` calendar versioning (tracked in [`VERSION`](./VERSION) and GitHub Releases), where `N` increments for each release on the same day. The first release using this scheme is `2026.12.23.1`.

## License

MIT — see [LICENSE](./LICENSE).
