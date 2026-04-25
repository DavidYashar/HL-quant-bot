@echo off
setlocal
cd /d "%~dp0"

REM Simple launcher for the live smoke test (dry-run by default).
REM Usage: .\smoke.cmd

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m live_smoke_test %*
) else (
  python -m live_smoke_test %*
)
