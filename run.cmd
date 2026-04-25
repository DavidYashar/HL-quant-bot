@echo off
setlocal
cd /d "%~dp0"

REM Simple launcher for the main bot (Windows).
REM Usage (PowerShell or CMD): .\run.cmd

REM ---- COINS ----
REM Default-dex (USDC) crypto + HIP-3 builder dex (xyz:CL = WTI crude oil, isolated $50 pool).
REM Strategy params for xyz:CL come from COIN_STRATEGY_OVERRIDES (in config.py).
if not defined COINS set "COINS=BTC,ETH,HYPE,TON,ASTER,NEAR,LINK,TAO,ENA,XPL,xyz:CL"

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "main.py" %*
) else (
  python "main.py" %*
)
