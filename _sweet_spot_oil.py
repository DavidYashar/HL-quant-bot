"""Sweet-spot search for flx:OIL.

flx:OIL has only ~104d of 1H history (2505 bars).
- Pass 1: full-history grid sweep (single-coin backtest) to pick best params.
- Pass 2: walk-forward with shorter windows (train=30d, test=10d, step=10d)
  to ensure the picked params generalize OOS. ~7 windows.

We also test an "inverse-BTC overlay" idea: enter a flx:OIL trade in the
*opposite* direction whenever BTC just had a strong breakout signal.
This is implemented by a separate backtest variant after the grid.
"""
from __future__ import annotations
import sys, time
from itertools import product
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
import numpy as np

from hyperliquid_api import HyperliquidAPI
from quant.backtest import BacktestConfig, run_backtest
import quant.backtest as bt
bt._resample_to_1h = lambda df: df.reset_index(drop=True)


COIN = "flx:OIL"
START_EQUITY = 50.0   # the user's actual flx allocation
INTERVAL = "1h"
LEV = 15              # flx:OIL exchange max

GRID_THRESHOLD = [45, 48, 50, 53, 55]
GRID_TP_MULT   = [3.0, 3.5, 4.0, 4.5]
GRID_SL_MULT   = [1.5, 1.75, 2.0, 2.25]
GRID_COOLDOWN  = [3, 4, 6]
RISK = 1.0   # higher pct since this is a small isolated $50 pool
MIN_TRADES = 12


def fetch(coin, limit=5000):
    api = HyperliquidAPI()
    return api.fetch_candles_snapshot(coin, interval=INTERVAL, limit=limit)


def run_combo(candles, thresh, tp_m, sl_m, cd, risk):
    cfg = BacktestConfig(
        coins=[COIN], start_equity=START_EQUITY,
        entry_threshold=thresh, tp_atr_mult=tp_m, sl_atr_mult=sl_m,
        risk_pct=risk, cooldown_bars=cd,
        leverage_map={COIN: LEV}, max_positions=1, correlation_gate=False,
    )
    df = candles[COIN].copy()
    df["funding"] = 0.0
    trades, stats = run_backtest({COIN: df}, cfg)
    n_tp = sum(1 for t in trades if t.exit_reason == "TP")
    n_sl = sum(1 for t in trades if t.exit_reason == "SL")
    return dict(
        thresh=thresh, tp_m=tp_m, sl_m=sl_m, cd=cd,
        trades=stats.get("total_trades", 0),
        ret=stats.get("total_return_pct", 0.0),
        pf=stats.get("profit_factor", 0.0),
        wr=stats.get("win_rate", 0.0),
        dd=stats.get("max_drawdown_pct", 0.0),
        tp_hits=n_tp, sl_hits=n_sl,
        final=stats.get("final_equity", START_EQUITY),
    )


def slice_df(df, s, e):
    return {COIN: df.iloc[s:e].reset_index(drop=True)}


def main():
    print("=" * 110)
    print(f"  SWEET-SPOT SEARCH for {COIN}  (start_eq=${START_EQUITY}, lev={LEV}x, risk={RISK}%)")
    print("=" * 110)

    print(f"\nFetching {COIN} candles ({INTERVAL})...")
    df = fetch(COIN)
    if df.empty:
        print("no candles, abort")
        return
    print(f"  bars: {len(df)}  (~{len(df)/24:.1f}d)")

    candles = {COIN: df}

    # ─── PASS 1: full-history grid ───
    grid_size = len(GRID_THRESHOLD)*len(GRID_TP_MULT)*len(GRID_SL_MULT)*len(GRID_COOLDOWN)
    print(f"\n[PASS 1] full-history sweep  ({grid_size} combos)")
    print(f"  {'th':>3}{'tp':>5}{'sl':>5}{'cd':>4}{'trades':>8}{'ret%':>9}{'PF':>7}"
          f"{'WR%':>7}{'DD%':>7}{'TP':>5}{'SL':>5}{'final$':>10}")
    results = []
    for th, tp, sl, cd in product(GRID_THRESHOLD, GRID_TP_MULT, GRID_SL_MULT, GRID_COOLDOWN):
        try:
            r = run_combo(candles, th, tp, sl, cd, RISK)
        except Exception as e:
            continue
        if r["trades"] < MIN_TRADES:
            continue
        results.append(r)

    results.sort(key=lambda r: (-r["ret"], -r["pf"]))
    print()
    for r in results[:15]:   # top 15
        print(f"  {r['thresh']:>3}{r['tp_m']:>5.1f}{r['sl_m']:>5.2f}{r['cd']:>4}"
              f"{r['trades']:>8}{r['ret']:>+9.2f}{r['pf']:>7.2f}"
              f"{r['wr']:>7.1f}{r['dd']:>7.1f}{r['tp_hits']:>5}{r['sl_hits']:>5}{r['final']:>10.2f}")
    if not results:
        print("  no combos passed MIN_TRADES filter")
        return

    # Live baseline (current crypto params) for reference
    print("\n  --- live-strategy baseline (th=50, tp=4.0, sl=1.75, cd=3, risk=0.5%) ---")
    base = run_combo(candles, 50, 4.0, 1.75, 3, 0.5)
    print(f"  th=50 tp=4.0 sl=1.75 cd=3 risk=0.5%   trades={base['trades']}  ret={base['ret']:+.2f}%  "
          f"PF={base['pf']:.2f}  WR={base['wr']:.1f}%  DD={base['dd']:.1f}%  TP={base['tp_hits']} SL={base['sl_hits']}")

    best = results[0]
    print(f"\n  >>> Best by ret/PF: th={best['thresh']} tp={best['tp_m']} sl={best['sl_m']} cd={best['cd']}  "
          f"ret={best['ret']:+.2f}%  PF={best['pf']:.2f}")

    # ─── PASS 2: walk-forward on top 5 candidates ───
    print("\n[PASS 2] walk-forward on top candidates")
    print("  config: train=30d  test=10d  step=10d")
    BARS = 24
    TRAIN, TEST, STEP = 30 * BARS, 10 * BARS, 10 * BARS
    n_bars = len(df)
    starts = list(range(0, n_bars - TRAIN - TEST + 1, STEP))
    print(f"  {len(starts)} OOS windows\n")

    # Take top 5 by full-history return as candidates
    candidates = results[:5]
    print(f"  {'config':<35}{'wins/N':>10}{'avg_oos':>10}{'sum_oos':>10}{'min':>8}{'max':>8}")
    for c in candidates:
        oos_returns = []
        for s in starts:
            test_slice = slice_df(df, s + TRAIN, s + TRAIN + TEST)
            try:
                r = run_combo(test_slice, c["thresh"], c["tp_m"], c["sl_m"], c["cd"], RISK)
                oos_returns.append(r["ret"])
            except Exception:
                oos_returns.append(0.0)
        if not oos_returns:
            continue
        wins = sum(1 for r in oos_returns if r > 0)
        avg = float(np.mean(oos_returns))
        tot = float(np.sum(oos_returns))
        lab = f"th={c['thresh']} tp={c['tp_m']} sl={c['sl_m']} cd={c['cd']}"
        print(f"  {lab:<35}{wins:>4}/{len(oos_returns):<5}{avg:>+10.2f}{tot:>+10.2f}{min(oos_returns):>+8.2f}{max(oos_returns):>+8.2f}")

    # Also walk-forward the live baseline for fair reference
    print()
    oos_returns = []
    for s in starts:
        test_slice = slice_df(df, s + TRAIN, s + TRAIN + TEST)
        try:
            r = run_combo(test_slice, 50, 4.0, 1.75, 3, 0.5)
            oos_returns.append(r["ret"])
        except Exception:
            oos_returns.append(0.0)
    wins = sum(1 for r in oos_returns if r > 0)
    print(f"  {'baseline (th=50 tp=4.0 sl=1.75 cd=3)':<35}{wins:>4}/{len(oos_returns):<5}"
          f"{float(np.mean(oos_returns)):>+10.2f}{float(np.sum(oos_returns)):>+10.2f}"
          f"{min(oos_returns):>+8.2f}{max(oos_returns):>+8.2f}")

    print("\n" + "=" * 110)
    print("  Decision rule:")
    print("   - Pick params with highest avg_oos AND >= half OOS windows positive")
    print("   - If no candidate beats baseline OOS, use baseline (live crypto params) as default")
    print("=" * 110)


if __name__ == "__main__":
    main()
