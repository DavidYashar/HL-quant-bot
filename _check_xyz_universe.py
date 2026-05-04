"""Survey the entire xyz HIP-3 builder dex: list all assets, then for each
candidate (esp. SP500USD) print market context + a live-params backtest.
"""
from __future__ import annotations
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests
from config import Config
from hyperliquid_api import HyperliquidAPI

INFO = Config.INFO_URL

print("=" * 90)
print("  xyz dex universe survey")
print("=" * 90)

# 1) Pull meta + ctxs for the whole xyz dex
r = requests.post(INFO, json={"type": "metaAndAssetCtxs", "dex": "xyz"}, timeout=15).json()
universe = r[0]["universe"]
ctxs = r[1]

print(f"\n[1] xyz dex universe ({len(universe)} assets)")
print(f"  {'name':<22} {'maxLev':>6} {'mark':>12} {'OI_usd':>14} {'vol_24h_usd':>14} {'fund/h%':>9}")
print("  " + "-" * 88)
rows = []
for u, c in zip(universe, ctxs):
    name = u.get("name", "?")
    maxLev = u.get("maxLeverage", 0)
    mark = float(c.get("markPx") or 0)
    oi_sz = float(c.get("openInterest") or 0)
    vol = float(c.get("dayNtlVlm") or 0)
    fund = float(c.get("funding") or 0) * 100
    rows.append((name, maxLev, mark, oi_sz * mark, vol, fund))
    print(f"  {name:<22} {maxLev:>6} {mark:>12.4f} {oi_sz*mark:>14,.0f} {vol:>14,.0f} {fund:>+9.4f}")

# 2) For SP500USD specifically (and any asset matching SP500/NDX/QQQ etc.), backtest
import quant.backtest as bt
from quant.backtest import BacktestConfig, run_backtest
bt._resample_to_1h = lambda df: df.reset_index(drop=True)

api = HyperliquidAPI()
api.load_builder_dex("xyz")

CANDIDATE_KEYS = ["SP500", "BRENT", "SILVER", "XYZ100", "JP225", "COPPER", "NATGAS", "PLATINUM"]
candidates = [r[0] for r in rows if any(k in r[0].upper() for k in CANDIDATE_KEYS)]

print(f"\n[2] Candidates to evaluate: {candidates}")

for sym in candidates:
    print("\n" + "=" * 90)
    print(f"  Backtest: {sym}")
    print("=" * 90)
    try:
        df = api.fetch_candles_snapshot(sym, interval="1h", limit=5000)
        print(f"  bars: {len(df)} (~{len(df)/24:.1f}d)  range: {df['time'].min() if 'time' in df.columns else '?'} -> {df['time'].max() if 'time' in df.columns else '?'}")
        df["funding"] = 0.0
        LEV = api.get_max_leverage(sym)

        for risk_pct, label in [(0.5, "live-crypto risk=0.5%"), (2.0, "xyz-pool risk=2.0%"), (3.0, "xyz-pool risk=3.0% (current xyz:CL)")]:
            cfg = BacktestConfig(
                coins=[sym], start_equity=50.0,
                entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75,
                risk_pct=risk_pct, cooldown_bars=3,
                leverage_map={sym: LEV}, max_positions=1, correlation_gate=False,
            )
            trades, stats = run_backtest({sym: df}, cfg)
            print(f"  {label:<40}  trades={stats.get('total_trades',0):>3}  "
                  f"ret={stats.get('total_return_pct',0):+7.2f}%  "
                  f"PF={stats.get('profit_factor',0):>5.2f}  "
                  f"WR={stats.get('win_rate',0):>5.1f}%  "
                  f"DD={stats.get('max_drawdown_pct',0):>5.1f}%")

        # Try the xyz:CL override exact params (th=50, tp=3.5, sl=1.5, cd=3, risk=3.0)
        cfg_cl = BacktestConfig(
            coins=[sym], start_equity=50.0,
            entry_threshold=50, tp_atr_mult=3.5, sl_atr_mult=1.5,
            risk_pct=3.0, cooldown_bars=3,
            leverage_map={sym: LEV}, max_positions=1, correlation_gate=False,
        )
        trades, stats = run_backtest({sym: df}, cfg_cl)
        print(f"  {'xyz:CL override (tp=3.5,sl=1.5,risk=3%)':<40}  trades={stats.get('total_trades',0):>3}  "
              f"ret={stats.get('total_return_pct',0):+7.2f}%  "
              f"PF={stats.get('profit_factor',0):>5.2f}  "
              f"WR={stats.get('win_rate',0):>5.1f}%  "
              f"DD={stats.get('max_drawdown_pct',0):>5.1f}%")
    except Exception as e:
        print(f"  ERR fetching/backtesting {sym}: {e}")
