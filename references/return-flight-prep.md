# Return Flight Prep Routine

When the user asks to run the **return flight prep routine** (or asks to prep a Rivian for a return flight):

1. **Auto-Detect Destination Airport, Next Return Flight & Parked Rivian**:
   - Scan Google Calendar (via `gcalendar`) to find the next upcoming return flight and extract the **destination airport**, **flight number**, **date**, and **scheduled arrival time**. Only ask the user for flight info if no return flight is found on the calendar.
   - Run `status --json` across all Rivians (and `drive-time "<vehicle>" "<airport>" --json` if needed) to find which Rivian is currently parked at that airport, while capturing its current SoC, charge limit, and plugged-in status (`charger_state` / `charge_port`). If none or multiple vehicles match, ask the user to confirm the target vehicle.
   - Use default preferences unless the user specifies otherwise: **target charge limit 85%** (only applicable if plugged in) and **cabin pre-conditioning temp 70°F** (plus **defrost** if requested or needed for weather).
2. **Verify Live Flight Schedule & Charging Plan**:
   - Look up the detected flight's live/scheduled arrival time via `search_web` in local time.
   - If the vehicle is plugged in, calculate how far in advance to bump the charge limit so it reaches target SoC before landing assuming **4 kW** charging available (e.g., `needed_kwh = (target_soc - current_soc) / 100 * battery_capacity_kwh`, `hours = needed_kwh / 4.0`, plus a ~30–60 min buffer). If unplugged (typical at airport parking), note the current SoC/range and omit the charge-bump timer.
3. **Preview & Confirm**:
   - Run `--dry-run` for `climate on` (and `charge limit` if plugged in), and present the detected **vehicle**, **flight & arrival time**, **charge-bump time** (if applicable), **flight check-in schedule** (T−60 min, T−30 min before current estimated arrival), and **pre-conditioning time (T−20 min before arrival)** for explicit user confirmation.
4. **Schedule Timers & Adaptive Flight Check-Ins** (using `schedule` and `manage_task`):
   - **Charge Bump Timer**: At the calculated start time, run `charge limit "<vehicle>" <limit> --confirm --wait`, check `status "<vehicle>"`, and if plugged in and charging did not resume automatically, run `charge start "<vehicle>" --confirm --wait` and verify with `status`.
   - **Rolling Flight Check-In Timers (T−60 min, T−30 min)**:
     - Schedule the first check-in ~60 minutes before the scheduled arrival time (or immediately/at T−30 min if already within 60 minutes).
     - At each check-in, look up live flight status via `search_web` to get the current estimated arrival time.
     - If the estimated arrival time has shifted (delayed or early by >3–5 minutes), use `manage_task` (`list` / `kill`) to cancel any pending later flight check-ins and the pending pre-conditioning timer, then **re-schedule** any remaining check-in (e.g., T−30 min, or another T−60 min check-in if delayed beyond an hour) and the **T−20 min pre-conditioning timer** based on the **updated arrival time**. (If the charge bump timer hasn't fired yet and the flight is significantly delayed, reschedule it as well.)
   - **Pre-Conditioning Timer (T−20 min)**: At **20 minutes before the latest estimated arrival time**, run `climate on "<vehicle>" --temp <temp> [--defrost] --confirm --wait` and verify with `status "<vehicle>"`.
