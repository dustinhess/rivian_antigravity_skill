---
name: rivian
description: >-
  Monitor and control multiple Rivian vehicles (R1S, R1T, R2) via
  GraphQL/Parallax APIs with confirmed writes, plus Google Calendar
  trip/return-flight prep. Use for Rivian battery/SoC, range, charging,
  charge limit, cabin climate/defrost, health, navigation, or departure
  schedules.
---

# Rivian Multi-Vehicle Assistant Skill

Monitor and control multiple Rivian vehicles using [rivian_cli.py](./scripts/rivian_cli.py).

## Safety & Authorization Policy (Strict)

1. **Read-Only by Default**: `check`, `vehicles`, `status`, `health`, `battery-history`, `drive-time`, and `charging-schedules` are safe to run without confirmation.
2. **Always Disambiguate Between Multiple Rivians**: **NEVER** guess which vehicle to control. If not specified by name, alias, model, or VIN, check `vehicles` / `status` and ask the user to confirm.
3. **Explicit Confirmation Required for All Writes**: **NEVER** run `charge`, `climate`, `wake`, `enroll-key`, `departure-schedule`, or `send-location` without explicit user approval (or an approved automation). Preview first (`--dry-run`), state the exact **vehicle**, **command**, and **target value**, pass `--confirm --wait` only after approval, then verify with `status`.
4. **Credential Hygiene**: Tokens/keys live in `~/.config/rivian/session.json` and `keys.json` (`chmod 600`). Never print or echo passwords, tokens, or private keys.

## Invocation

```bash
~/.gemini/config/skills/rivian/.venv/bin/python3 ~/.gemini/config/skills/rivian/scripts/rivian_cli.py <subcommand> [args]
```

- Invoke directly without shell variable expansion. Use `BypassSandbox: true` if outbound HTTPS/WSS (`rivian.com` / `api.rivian.com`) is blocked.

## Subcommands

### Read-Only

| Subcommand | Purpose & Key Flags |
| :--- | :--- |
| `check` / `vehicles` | Verify session/keys; list vehicles and aliases |
| `status [vehicle]` | SoC, range, charging, climate (`--json`, `--log-health`) |
| `health [vehicle]` | HV/12V battery, tires (`--psi`), fluids, DTCs, OTAs (`--alerts-only`) |
| `battery-history` | View HV battery capacity & health trend (`battery_health_history.jsonl`) |
| `drive-time <vehicle> <dest>` | Estimate distance & duration from current GPS (`--json`) |
| `charging-schedules` | List configured charging schedules |

### Confirmed Writes

All `charge`, `climate`, and `wake` commands require an enrolled phone key and accept `--dry-run` or `--confirm --wait`. `send-location` and `departure-schedule create` work without a phone key.

| Subcommand | Purpose & Constraints |
| :--- | :--- |
| `charge limit <vehicle> <50-100>` | Set target charge limit (%) |
| `charge start\|stop <vehicle>` | Start or stop charging |
| `climate on\|off <vehicle>` | Cabin pre-conditioning (`--temp 61-84\|LO\|HI`, `--defrost`) |
| `climate temp <vehicle> <val>` | Set target temperature (`61-84°F` / `16-29°C`, `LO`, `HI`) |
| `climate defrost <vehicle> on\|off` | Toggle front defrost/defog |
| `wake <vehicle>` | Wake a sleeping vehicle |
| `send-location <vehicle> <dest> --confirm` | Send address/coordinates to vehicle navigation |
| `departure-schedule create <vehicle> --name <N> --days <D> --time <HH:MM> --temp <T> --confirm` | Create recurring cabin pre-conditioning schedule |

## Calendar-Integrated Workflows

Combine with `gcalendar`:
1. **Evening Trip-Prep**: Check tomorrow's calendar for long drives/early departures; compare `status --json` SoC/limit/plugged-in state and propose raising charge limit if needed.
2. **Pre-Departure Conditioning**: 15–20 min before events with a physical `location`, offer `climate on` and `send-location`.
3. **Automations**: Follow quiet-on-success (only alert on actionable issues like unplugged/low SoC or failed commands).

## References

- **Return Flight Prep Routine**: Read [return-flight-prep.md](./references/return-flight-prep.md) when prepping a Rivian for a return flight.
- **One-Time Setup, API & Troubleshooting**: Read [api_reference.md](./references/api_reference.md) for `login`/`verify-otp`/`alias`/`pair-ble`, Parallax vs. legacy routing, and error handling.
