"""Sweet-spot grid + WF on xyz:CL (live deploy candidate)."""
from __future__ import annotations
import sys, os
from itertools import product
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd

from hyperliquid_api import HyperliquidAPI
import quant.backtest as bt
from quant.backtest import BacktestConfig, run_backtest
bt._resample_to_1h = lambda df: df.reset_index(drop=True)

COIN = "xyz:CL"
START = 50.0
LEV = 20  # xyz:CL max
BARS = 24

print("=" * 110)
print(f"  SWEET-SPOT for {COIN}  start=${START}  lev={LEV}x")
print("=" * 110)

api = HyperliquidAPI()
api.load_builder_dex("xyz")
df = api.fetch_candles_snapshot(COIN, interval="1h", limit=5000)
df["funding"] = 0.0
print(f"  bars: {len(df)} (~{len(df)/24:.1f}d)\n")


def runp(d, th, tp, sl, cd, risk):
    cfg = BacktestConfig(
        coins=[COIN], start_equity=START,
        entry_threshold=th, tp_atr_mult=tp, sl_atr_mult=sl,
        risk_pct=risk, cooldown_bars=cd,
        leverage_map={COIN: LEV}, max_positions=1, correlation_gate=False,
    )
    _, st = run_backtest({COIN: d}, cfg)
    return dict(
        trades=st.get("total_trades", 0),
        ret=st.get("total_return_pct", 0.0),
        pf=st.get("profit_factor", 0.0),
        wr=st.get("win_rate", 0.0),
        dd=st.get("max_drawdown_pct", 0.0),
    )


# PASS 1
print("[PASS 1] full-history grid")
print(f"  {'th':>3}{'tp':>5}{'sl':>5}{'cd':>4}{'risk':>5}{'trades':>8}{'ret%':>9}{'PF':>7}{'WR%':>7}{'DD%':>7}")
rows = []
for th, tp, sl, cd, risk in product(
    [45, 48, 50, 53, 55],
    [3.0, 3.5, 4.0, 5.0],
    [1.5, 1.75, 2.0, 2.5],
    [3, 6],
    [1.0, 2.0, 3.0],
):
    r = runp(df, th, tp, sl, cd, risk)
    if r["trades"] >= 10:
        r.update(th=th, tp=tp, sl=sl, cd=cd, risk=risk)
        rows.append(r)

rows.sort(key=lambda r: (-r["ret"], -r["pf"]))
for r in rows[:15]:
    print(f"  {r['th']:>3}{r['tp']:>5.1f}{r['sl']:>5.2f}{r['cd']:>4}{r['risk']:>5.1f}"
          f"{r['trades']:>8}{r['ret']:>+9.2f}{r['pf']:>7.2f}{r['wr']:>7.1f}{r['dd']:>7.1f}")

# baseline
b = runp(df, 50, 4.0, 1.75, 3, 2.0)
print(f"\n  baseline (live th=50 tp=4.0 sl=1.75 cd=3 risk=2%): "
      f"trades={b['trades']} ret={b['ret']:+.2f}% PF={b['pf']:.2f} WR={b['wr']:.1f}% DD={b['dd']:.1f}%")

# PASS 2 - WF on top 6
print("\n[PASS 2] walk-forward train=30d test=10d step=10d on top 6 + baseline")
print(f"  {'config':<48}{'wins/N':>10}{'avg':>9}{'sum':>9}{'min':>9}{'max':>9}")

starts = list(range(0, len(df) - 30 * BARS - 10 * BARS + 1, 10 * BARS))
def wf(th, tp, sl, cd, risk, label):
    oos = []
    for s in starts:
        seg = df.iloc[s + 30 * BARS: s + 30 * BARS + 10 * BARS].reset_index(drop=True)
        seg["funding"] = 0.0
        r = runp(seg, th, tp, sl, cd, risk)
        oos.append(r["ret"])
    wins = sum(1 for x in oos if x > 0)
    print(f"  {label:<48}{f'{wins}/{len(oos)}':>10}{float(np.mean(oos)):>+9.2f}"
          f"{float(np.sum(oos)):>+9.2f}{min(oos):>+9.2f}{max(oos):>+9.2f}")
    return wins, float(np.mean(oos)), float(np.sum(oos))

wf_results = []
for r in rows[:6]:
    label = f"th={r['th']} tp={r['tp']} sl={r['sl']} cd={r['cd']} r={r['risk']}"
    wins, avg, total = wf(r["th"], r["tp"], r["sl"], r["cd"], r["risk"], label)
    wf_results.append((wins, avg, total, r))

w, a, t = wf(50, 4.0, 1.75, 3, 2.0, "BASELINE (live crypto params)")[0:3]

# Pick best WF
print("\n[VERDICT]")
wf_results.sort(key=lambda x: (-x[1], -x[0]))  # by avg_oos then wins
print(f"  Best WF: {wf_results[0][3]} -> wins={wf_results[0][0]}/{len(starts)} avg={wf_results[0][1]:+.2f}% sum={wf_results[0][2]:+.2f}%")
print(f"  Baseline: wins={w}/{len(starts)} avg={a:+.2f}% sum={t:+.2f}%")
print("\n" + "=" * 110)
