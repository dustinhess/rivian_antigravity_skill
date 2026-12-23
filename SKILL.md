---
name: rivian
description: >-
  Monitor and control Rivian vehicles via CLI with read-only defaults
  and confirmed writes. Use for battery/SoC, range, charging, cabin climate,
  health, navigation, or trip prep.
---

# Rivian Multi-Vehicle Skill

Monitor and control Rivian vehicles using [rivian_cli.py](./scripts/rivian_cli.py).

## Safety & Authorization Policy

1. **Read-Only by Default**: `check`, `vehicles`, `status`, `health`, `battery-history`, `drive-time`, and `charging-schedules` are safe without confirmation.
2. **Always Disambiguate Vehicles**: Never guess which vehicle to control. If not specified by name, alias, model, or VIN, check `vehicles` / `status` and ask the user to confirm.
3. **Explicit Confirmation for All Writes**: Never run `charge`, `climate`, `wake`, `enroll-key`, `departure-schedule`, or `send-location` without explicit user approval (or an approved automation). Preview first (`--dry-run`), state the exact **vehicle**, **command**, and **target value**, use only flags supported by the command, with `--confirm` and where supported `--wait`, only after approval, then verify with `status`.
4. **Credential Hygiene**: Tokens/keys live in `~/.config/rivian/session.json` and `keys.json` (`chmod 600`). Never print passwords, tokens, or private keys.

## Invocation

```bash
~/.agents/skills/rivian/.venv/bin/python3 ~/.agents/skills/rivian/scripts/rivian_cli.py <subcommand> [args]
```

## Discovery and diagnostics

- Use `capabilities --json` for the vehicle’s advertised features, client command routes, key and BLE status. A client command is not evidence of permission, vehicle compatibility or an exposed CLI action. Use subcommand help for supported controls. Never broaden write permissions from discovered fields.
- Use `discover [vehicle] --json` to compare queryable client properties with returned values and timestamps. Location, keys and credentials stay out of this inventory. Use `status` for individual readings and `health --psi` for tire pressure.
- Run `diagnose [vehicle] --psi --json` to check alerts, data age and trends. For ongoing monitoring add `--record` to retain up to 365 private observations per vehicle, without GPS or VIN. The existing `battery-history` command remains available for older logs. Capacity changes are estimates. Verify trends across comparable temperatures and charge levels before inferring degradation.
- Only supply `--input-kwh` for a single selected vehicle when metered energy is available for the matching interval. Charging efficiency is unknown without meter data. Effective battery charging rate and wall consumption differ.
- For trip preparation, use available calendar and flight tools with [return flight planning](./references/return-flight-prep.md). For an upcoming drive use `drive-time` with the physical destination, compare range, charge level, plug status and reserve, then preview any proposed changes. Never schedule a command without authorization. Stay quiet on successful automated runs.
- Use `--help` and subcommand help for current arguments and [the API reference](./references/api_reference.md) for enrollment, troubleshooting and dispatch. Keep confirmation, vehicle selection and post-command verification mandatory for all controls.
