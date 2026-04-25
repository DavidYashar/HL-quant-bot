@echo off
REM Append last 10 days of candles + funding to the Postgres warehouse.
REM Run weekly (or schedule via Task Scheduler).
cd /d %~dp0
call .venv\Scripts\activate.bat
.venv\Scripts\python.exe -m warehouse.weekly_update %*
