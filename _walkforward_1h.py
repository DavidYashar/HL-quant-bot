"""Walk-forward optimization on 1H candles.

Same as _walkforward.py but uses 1H bars (max history ~208d).
This gives ~25 walk-forward windows instead of 3 on 15m, far more
statistically meaningful.

Implementation note: backtest.py internally resamples 15m -> 1h for regime
detection. Since our input is already 1h, we monkey-patch _resample_to_1h
to identity (same trick as _per_coin_bt_1h.py).
"""
from __future__ import annotations

import sys
import time
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd

from hyperliquid_api import HyperliquidAPI
from quant.backtest import BacktestConfig, run_backtest
from quant.engine import QuantConfig
import quant.backtest as bt

# Treat 1h candles as already-1h for the backtester's regime resample step
bt._resample_to_1h = lambda df: df.reset_index(drop=True)

# ────────────────────────────────────────────────────────────
# Walk-forward configuration  (1H timeframe)
# ────────────────────────────────────────────────────────────

COINS = QuantConfig().coins
LEV_MAP = QuantConfig().leverage_map
START_EQUITY = 200.0

INTERVAL = "1h"
BARS_PER_DAY = 24

TOTAL_BARS = 5000          # ~208 days
TRAIN_DAYS = 60            # 60d train
TEST_DAYS = 14             # 2-week OOS
STEP_DAYS = 14

TRAIN_BARS = TRAIN_DAYS * BARS_PER_DAY      # 1440
TEST_BARS = TEST_DAYS * BARS_PER_DAY        # 336
STEP_BARS = STEP_DAYS * BARS_PER_DAY        # 336

# Cooldowns scaled to the 1h timeframe (12 bars on 15m == 3h ; on 1h, 3 bars == 3h)
GRID_THRESHOLD = [45, 48, 50, 53]
GRID_TP_MULT   = [3.5, 4.0]
GRID_SL_MULT   = [1.75, 2.0, 2.25]
GRID_RISK      = [0.5]
GRID_COOLDOWN  = [3, 4]                     # 3h, 4h
# Total: 4 × 2 × 3 × 1 × 2 = 48 combos per window

MIN_TRADES_FOR_SELECTION = 15  # 1H -> fewer trades expected per window


def slice_dict(candles, s, e):
    return {c: df.iloc[s:e].reset_index(drop=True) for c, df in candles.items()}


def run_combo(candles, thresh, tp_m, sl_m, risk, cd):
    cfg = BacktestConfig(
        coins=list(candles.keys()),
        start_equity=START_EQUITY,
        entry_threshold=thresh,
        tp_atr_mult=tp_m,
        sl_atr_mult=sl_m,
        risk_pct=risk,
        cooldown_bars=cd,
        leverage_map=LEV_MAP,
        max_positions=len(candles),
        correlation_gate=True,
    )
    _, stats = run_backtest(candles, cfg)
    return {
        "thresh": thresh, "tp_m": tp_m, "sl_m": sl_m, "risk": risk, "cd": cd,
        "trades": stats.get("total_trades", 0),
        "wr": stats.get("win_rate", 0.0),
        "pf": stats.get("profit_factor", 0.0),
        "ret": stats.get("total_return_pct", 0.0),
        "dd": stats.get("max_drawdown_pct", 0.0),
        "final_eq": stats.get("final_equity", START_EQUITY),
    }


def sweep_window(candles_slice):
    results = []
    for thresh, tp_m, sl_m, risk, cd in product(
        GRID_THRESHOLD, GRID_TP_MULT, GRID_SL_MULT, GRID_RISK, GRID_COOLDOWN
    ):
        try:
            r = run_combo(candles_slice, thresh, tp_m, sl_m, risk, cd)
            if r["trades"] >= MIN_TRADES_FOR_SELECTION:
                results.append(r)
        except Exception:
            continue
    if not results:
        return None
    results.sort(key=lambda r: (-r["ret"], -r["pf"]))
    return results[0]


def main():
    api = HyperliquidAPI()
    print(f"\n{'═'*92}")
    print(f"  WALK-FORWARD OPTIMIZATION  (1H candles)")
    print(f"  Universe: {COINS}")
    print(f"  Train={TRAIN_DAYS}d  Test={TEST_DAYS}d  Step={STEP_DAYS}d  Interval={INTERVAL}")
    print(f"  Grid: {len(GRID_THRESHOLD)*len(GRID_TP_MULT)*len(GRID_SL_MULT)*len(GRID_RISK)*len(GRID_COOLDOWN)} combos per window")
    print(f"{'═'*92}\n")

    print("Fetching candles...")
    candles = {}
    for coin in COINS:
        try:
            df = api.fetch_candles_snapshot(coin, interval=INTERVAL, limit=TOTAL_BARS)
            if df is None or df.empty or len(df) < TRAIN_BARS + TEST_BARS:
                print(f"  {coin:<8}: SKIP ({0 if df is None else len(df)} bars, need >= {TRAIN_BARS+TEST_BARS})")
                continue
            candles[coin] = df.reset_index(drop=True)
            print(f"  {coin:<8}: {len(df)} bars")
        except Exception as e:
            print(f"  {coin:<8}: ERROR {e}")

    if not candles:
        print("No data, exiting.")
        return

    # ── Merge funding-rate history onto each coin's 1h candles ──
    print("\nFetching funding history (hourly)...")
    funding_coverage = {}
    for coin, df in candles.items():
        try:
            start_ms = int(df["timestamp"].iloc[0])
            end_ms = int(df["timestamp"].iloc[-1])
            fdf = api.fetch_funding_history(coin, start_ms, end_ms)
            if fdf is None or fdf.empty:
                df["funding"] = 0.0
                funding_coverage[coin] = 0
                print(f"  {coin:<8}: NO funding data, defaulting to 0.0")
                continue
            # left-asof merge: each candle gets the most recent funding rate <= its timestamp
            merged = pd.merge_asof(
                df.sort_values("timestamp"),
                fdf[["timestamp", "funding_rate"]].rename(columns={"funding_rate": "funding"}).sort_values("timestamp"),
                on="timestamp",
                direction="backward",
            )
            merged["funding"] = merged["funding"].fillna(0.0)
            candles[coin] = merged.reset_index(drop=True)
            funding_coverage[coin] = len(fdf)
            print(f"  {coin:<8}: {len(fdf)} funding rows, latest={fdf['funding_rate'].iloc[-1]*100:+.4f}%/h")
        except Exception as e:
            df["funding"] = 0.0
            funding_coverage[coin] = 0
            print(f"  {coin:<8}: funding ERROR {e}")

    n_bars = min(len(df) for df in candles.values())
    n_days = n_bars / BARS_PER_DAY
    print(f"\nUsable history: {n_bars} bars (~{n_days:.0f}d)")

    windows = []
    s = 0
    while s + TRAIN_BARS + TEST_BARS <= n_bars:
        windows.append((s, s + TRAIN_BARS, s + TRAIN_BARS + TEST_BARS))
        s += STEP_BARS
    print(f"Windows: {len(windows)}")
    if not windows:
        print("Not enough history.")
        return

    print(f"\n{'─'*92}")
    print(f"{'#':>3} {'TrainBars':>14} {'TestBars':>14}  Best in-sample params              OOS result")
    print(f"{'─'*92}")

    oos_records = []
    t0 = time.time()
    for i, (s, m, e) in enumerate(windows, 1):
        train_slice = slice_dict(candles, s, m)
        test_slice = slice_dict(candles, m, e)
        best = sweep_window(train_slice)
        if best is None:
            print(f"{i:>3}  bars {s:>5}-{m:<5}  bars {m:>5}-{e:<5}  no valid combo (>= {MIN_TRADES_FOR_SELECTION} trades)")
            continue
        oos = run_combo(test_slice, best["thresh"], best["tp_m"], best["sl_m"], best["risk"], best["cd"])
        is_str = (
            f"th={best['thresh']:.0f} tp={best['tp_m']:.1f} sl={best['sl_m']:.2f} cd={best['cd']:.0f} "
            f"-> IS ret={best['ret']:+5.1f}%"
        )
        oos_str = (
            f"OOS ret={oos['ret']:+6.2f}% PF={oos['pf']:.2f} WR={oos['wr']:.1f}% "
            f"trades={oos['trades']:>3} dd={oos['dd']:.1f}%"
        )
        print(f"{i:>3}  bars {s:>5}-{m:<5}  bars {m:>5}-{e:<5}  {is_str}  | {oos_str}")
        oos_records.append({
            "window": i,
            "is_params": dict((k, best[k]) for k in ("thresh", "tp_m", "sl_m", "risk", "cd")),
            "is_ret": best["ret"],
            "is_pf": best["pf"],
            "oos_ret": oos["ret"],
            "oos_pf": oos["pf"],
            "oos_wr": oos["wr"],
            "oos_trades": oos["trades"],
            "oos_dd": oos["dd"],
        })

    elapsed = time.time() - t0
    print(f"\nCompleted in {elapsed:.1f}s ({elapsed/60:.1f} min)")

    if not oos_records:
        print("No OOS results.")
        return

    # Summary
    df = pd.DataFrame(oos_records)
    avg_ret = df["oos_ret"].mean()
    sum_ret = df["oos_ret"].sum()
    avg_pf = df["oos_pf"].mean()
    avg_wr = df["oos_wr"].mean()
    total_trades = int(df["oos_trades"].sum())
    worst_dd = df["oos_dd"].max()
    n_pos = int((df["oos_ret"] > 0).sum())

    print(f"\n{'═'*92}")
    print(f"  STITCHED OUT-OF-SAMPLE PERFORMANCE  (1H)")
    print(f"{'═'*92}")
    print(f"  Windows tested:        {len(df)}")
    print(f"  Profitable windows:    {n_pos}/{len(df)}  ({n_pos/len(df)*100:.0f}%)")
    print(f"  Avg OOS ret per {TEST_DAYS}d: {avg_ret:+.2f}%")
    print(f"  Sum OOS ret (no comp): {sum_ret:+.2f}%")
    print(f"  Avg OOS profit factor: {avg_pf:.2f}")
    print(f"  Avg OOS win rate:      {avg_wr:.1f}%")
    print(f"  Total OOS trades:      {total_trades}")
    print(f"  Worst window DD:       {worst_dd:.1f}%")

    print(f"\n{'═'*92}")
    print(f"  PARAMETER STABILITY")
    print(f"{'═'*92}")
    for key in ["thresh", "tp_m", "sl_m", "cd"]:
        vals = [r["is_params"][key] for r in oos_records]
        modal = max(set(vals), key=vals.count)
        modal_share = vals.count(modal) / len(vals) * 100
        print(f"  {key:<8}: {vals}  | modal={modal} ({modal_share:.0f}%)")

    print(f"\n{'═'*92}")
    print(f"  IN-SAMPLE vs OUT-OF-SAMPLE GAP")
    print(f"{'═'*92}")
    avg_is = df["is_ret"].mean()
    gap = avg_is - avg_ret
    print(f"  Avg in-sample return:  {avg_is:+.2f}%")
    print(f"  Avg out-of-sample:     {avg_ret:+.2f}%")
    if abs(avg_is) > 1e-9:
        decay = gap / abs(avg_is) * 100
        print(f"  Decay:                 {gap:+.2f} pts  ({decay:+.0f}% of in-sample edge lost)")
    if avg_ret > 0 and gap < avg_is * 0.6:
        verdict = "ROBUST  - OOS keeps most of the in-sample edge"
    elif avg_ret > 0:
        verdict = "OK      - OOS profitable but loses lots of edge (some overfit)"
    elif avg_ret > -1.0:
        verdict = "WEAK    - OOS roughly flat; in-sample edge mostly luck"
    else:
        verdict = "FRAGILE - OOS negative; in-sample optimum is overfit"
    print(f"  Verdict:               {verdict}\n")


if __name__ == "__main__":
    main()
