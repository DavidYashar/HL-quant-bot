# Daily commands cheat sheet

A short reference for the day-to-day commands you'll actually type.
All commands are run from the repo root (`c:\Users\yasha\vsCode\hyperliquidBot`)
in PowerShell.

---

## Trading bot

```powershell
# Start the bot (uses .env, live mode if PAPER_TRADING=false)
.\run.cmd
```

To stop: `Ctrl+C` in the terminal. Open positions stay on the exchange
with their TP/SL trigger orders intact.

---

## Postgres warehouse

```powershell
# Append the last 10 days of candles + funding to Postgres.
# Safe to re-run anytime (UPSERT). Runs automatically once daily via
# Task Scheduler (see "Daily auto-update" below).
.\warehouse_update.cmd

# Inspect what's currently in the warehouse (rows + ts ranges per coin).
.\.venv\Scripts\python.exe -m warehouse.coverage

# Take one OI snapshot manually (the bot does this every scan automatically).
.\.venv\Scripts\python.exe -m warehouse.snapshot_oi
```

### Daily auto-update (one-time setup)

Schedule `warehouse_update.cmd` to run every day at 06:00 local. Run this
**once** in PowerShell as **Administrator**:

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\Users\yasha\vsCode\hyperliquidBot\warehouse_update.cmd"
$trigger = New-ScheduledTaskTrigger -Daily -At 6:00AM
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName "HL Warehouse Daily Update" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "Appends last 10d of HL candles + funding to Postgres" `
    -RunLevel Limited
```

After that, Windows runs it automatically forever — even after reboots.
If the PC is off at 06:00, `-StartWhenAvailable` makes it run on next boot.

```powershell
# Check status / when it last ran
Get-ScheduledTask -TaskName "HL Warehouse Daily Update" | Get-ScheduledTaskInfo

# Trigger it manually right now (good first-run sanity check)
Start-ScheduledTask -TaskName "HL Warehouse Daily Update"

# Remove the scheduled task (only if you want to disable it)
Unregister-ScheduledTask -TaskName "HL Warehouse Daily Update" -Confirm:$false
```

### One-time / occasional

```powershell
# First-time setup (already done — only needed on a fresh PC).
.\.venv\Scripts\python.exe -m warehouse.setup_db

# Full backfill of 240 days of 1H candles for all configured coins.
.\.venv\Scripts\python.exe -m warehouse.backfill_candles 1h 240

# Full backfill of 240 days of hourly funding for all configured coins.
.\.venv\Scripts\python.exe -m warehouse.backfill_funding 240
```

---

## Postgres service (Windows)

Postgres is installed as a Windows service set to **Automatic**, so it
starts on every boot. You normally do nothing.

```powershell
# Status
Get-Service postgresql-x64-17

# Manual control (rarely needed)
Start-Service postgresql-x64-17
Stop-Service  postgresql-x64-17
```

---

## Quick analysis scripts

```powershell
# On-exchange P&L summary since launch (Apr 19, 2026)
.\.venv\Scripts\python.exe _analyze_live.py

# Same, split into pre/post the 1H restart on Apr 22 22:00 UTC
.\.venv\Scripts\python.exe _analyze_live_split.py
```

---

## Walk-forward validation

```powershell
# Re-run the 1H walk-forward (10 windows, ~208d of HL history).
# Takes a few minutes. Prints stitched OOS performance + verdict.
.\.venv\Scripts\python.exe _walkforward_1h.py
```

---

## Reference

Full architecture, math, and roadmap:
[docs/base-bot-architecture.md](base-bot-architecture.md)
