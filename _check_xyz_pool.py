"""Verify xyz dex pool equity + xyz:CL market state + re-validate edge."""
from __future__ import annotations
import sys, os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests
from config import Config
from hyperliquid_api import HyperliquidAPI

WALLET = Config.ADDRESS

print("=" * 90)
print(f"  xyz pool / xyz:CL verification  wallet={WALLET}")
print("=" * 90)

# 1) Per-dex equity via clearinghouseState
def chs(dex: str):
    body = {"type": "clearinghouseState", "user": WALLET}
    if dex:
        body["dex"] = dex
    r = requests.post(Config.INFO_URL, json=body, timeout=15).json()
    return r

print("\n[1] Per-dex equity")
for dex in ["", "xyz", "flx"]:
    label = dex or "(default)"
    try:
        st = chs(dex)
        ms = st.get("marginSummary", {}) or {}
        acct_val = ms.get("accountValue", "0")
        withdrawable = st.get("withdrawable", "0")
        n_pos = len(st.get("assetPositions", []) or [])
        print(f"  dex={label:<10}  accountValue=${float(acct_val):>10.2f}  withdrawable=${float(withdrawable):>10.2f}  positions={n_pos}")
    except Exception as e:
        print(f"  dex={label:<10}  ERR {e}")

# 2) xyz:CL market context
print("\n[2] xyz:CL market state")
api = HyperliquidAPI()
api.load_builder_dex("xyz")
print(f"  xyz:CL asset_id    = {api.get_asset_id('xyz:CL')}")
print(f"  xyz:CL max_lev     = {api.get_max_leverage('xyz:CL')}")

r = requests.post(Config.INFO_URL, json={"type": "metaAndAssetCtxs", "dex": "xyz"}, timeout=15).json()
universe = r[0]["universe"]
ctxs = r[1]
for u, c in zip(universe, ctxs):
    if u["name"] == "xyz:CL":
        mark = float(c.get("markPx") or 0)
        oi = float(c.get("openInterest") or 0)
        vol = float(c.get("dayNtlVlm") or 0)
        fund = float(c.get("funding") or 0) * 100
        print(f"  mark=${mark:.4f}  OI_usd=${oi*mark:,.0f}  vol_24h=${vol:,.0f}  funding/h={fund:+.4f}%")
        break

# 3) Re-confirm xyz:CL edge with current live params
print("\n[3] Live-params backtest on xyz:CL (sanity check)")
import quant.backtest as bt
from quant.backtest import BacktestConfig, run_backtest
bt._resample_to_1h = lambda df: df.reset_index(drop=True)

df = api.fetch_candles_snapshot("xyz:CL", interval="1h", limit=5000)
print(f"  bars: {len(df)} (~{len(df)/24:.1f}d)")
df["funding"] = 0.0

START = 50.0
LEV = api.get_max_leverage("xyz:CL")

# match live crypto params
cfg = BacktestConfig(
    coins=["xyz:CL"], start_equity=START,
    entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75,
    risk_pct=0.5, cooldown_bars=3,
    leverage_map={"xyz:CL": LEV}, max_positions=1, correlation_gate=False,
)
trades, stats = run_backtest({"xyz:CL": df}, cfg)
print(f"  th=50 tp=4.0 sl=1.75 cd=3 risk=0.5%   "
      f"trades={stats.get('total_trades',0)}  ret={stats.get('total_return_pct',0):+.2f}%  "
      f"PF={stats.get('profit_factor',0):.2f}  WR={stats.get('win_rate',0):.1f}%  "
      f"DD={stats.get('max_drawdown_pct',0):.1f}%  final=${START*(1+stats.get('total_return_pct',0)/100):.2f}")

# Try a higher risk too (since pool is only $50, need bigger size to clear floor)
cfg2 = BacktestConfig(
    coins=["xyz:CL"], start_equity=START,
    entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75,
    risk_pct=2.0, cooldown_bars=3,
    leverage_map={"xyz:CL": LEV}, max_positions=1, correlation_gate=False,
)
trades2, stats2 = run_backtest({"xyz:CL": df}, cfg2)
print(f"  th=50 tp=4.0 sl=1.75 cd=3 risk=2.0%   "
      f"trades={stats2.get('total_trades',0)}  ret={stats2.get('total_return_pct',0):+.2f}%  "
      f"PF={stats2.get('profit_factor',0):.2f}  WR={stats2.get('win_rate',0):.1f}%  "
      f"DD={stats2.get('max_drawdown_pct',0):.1f}%  final=${START*(1+stats2.get('total_return_pct',0)/100):.2f}")

# 4) WF on live params
print("\n[4] Walk-forward live params on xyz:CL  (train=30d test=10d step=10d)")
import numpy as np
BARS = 24
TRAIN, TEST, STEP = 30 * BARS, 10 * BARS, 10 * BARS
oos = []
for s in range(0, len(df) - TRAIN - TEST + 1, STEP):
    seg = df.iloc[s + TRAIN: s + TRAIN + TEST].reset_index(drop=True)
    seg["funding"] = 0.0
    cfgw = BacktestConfig(
        coins=["xyz:CL"], start_equity=START,
        entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75,
        risk_pct=2.0, cooldown_bars=3,
        leverage_map={"xyz:CL": LEV}, max_positions=1, correlation_gate=False,
    )
    _, st = run_backtest({"xyz:CL": seg}, cfgw)
    oos.append(st.get("total_return_pct", 0.0))
wins = sum(1 for x in oos if x > 0)
print(f"  windows: {len(oos)}   wins: {wins}/{len(oos)}   "
      f"avg_oos={float(np.mean(oos)):+.2f}%   sum={float(np.sum(oos)):+.2f}%   "
      f"min={min(oos):+.2f}%  max={max(oos):+.2f}%")
print("  per-window:", [f"{x:+.2f}" for x in oos])

print("\n" + "=" * 90)
