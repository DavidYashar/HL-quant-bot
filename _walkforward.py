"""Walk-forward optimization on the live 10-coin universe.

Slides a (train_days, test_days) window across history.
For each window:
  1. Run a small parameter sweep on the TRAIN slice.
  2. Pick the best params (by return %, must have >=20 trades).
  3. Backtest those params on the TEST slice (out-of-sample).
  4. Record OOS performance.

Stitches all OOS slices to estimate honest live performance.
Also reports param stability — if best params jump wildly between windows,
the optimum is luck-driven (overfit) and the strategy is fragile.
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

# ────────────────────────────────────────────────────────────
# Walk-forward configuration
# ────────────────────────────────────────────────────────────

# Universe = live coin set
COINS = QuantConfig().coins
LEV_MAP = QuantConfig().leverage_map
START_EQUITY = 200.0

# History: 5000 bars × 15m = ~52 days
INTERVAL = "15m"
BARS_PER_DAY = 96  # 24h / 15m

TOTAL_BARS = 5000
TRAIN_DAYS = 30
TEST_DAYS = 7
STEP_DAYS = 7

TRAIN_BARS = TRAIN_DAYS * BARS_PER_DAY
TEST_BARS = TEST_DAYS * BARS_PER_DAY
STEP_BARS = STEP_DAYS * BARS_PER_DAY

# Parameter grid for inner sweep (smaller than the 360-combo full sweep so this
# completes in reasonable time across many windows)
GRID_THRESHOLD = [45, 48, 50, 53]
GRID_TP_MULT   = [3.5, 4.0]
GRID_SL_MULT   = [1.75, 2.0, 2.25]
GRID_RISK      = [0.5]
GRID_COOLDOWN  = [10, 12]
# Total: 4 × 2 × 3 × 1 × 2 = 48 combos per window

MIN_TRADES_FOR_SELECTION = 20  # ignore combos with too few trades to be meaningful


def slice_dict(candles: dict[str, pd.DataFrame], start_idx: int, end_idx: int) -> dict[str, pd.DataFrame]:
    """Return a slice of every coin's dataframe."""
    return {c: df.iloc[start_idx:end_idx].reset_index(drop=True) for c, df in candles.items()}


def run_combo(candles: dict, thresh: float, tp_m: float, sl_m: float, risk: float, cd: int) -> dict:
    """Run one backtest combo and return key stats."""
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


def sweep_window(candles_slice: dict) -> dict | None:
    """Run param sweep on a slice and return the best combo."""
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
    # Rank by return, tiebreak by PF
    results.sort(key=lambda r: (-r["ret"], -r["pf"]))
    return results[0]


def main():
    api = HyperliquidAPI()
    print(f"\n{'═'*84}")
    print(f"  WALK-FORWARD OPTIMIZATION")
    print(f"  Universe: {COINS}")
    print(f"  Train={TRAIN_DAYS}d  Test={TEST_DAYS}d  Step={STEP_DAYS}d")
    print(f"  Grid: {len(GRID_THRESHOLD)*len(GRID_TP_MULT)*len(GRID_SL_MULT)*len(GRID_RISK)*len(GRID_COOLDOWN)} combos per window")
    print(f"{'═'*84}\n")

    # Fetch all candles once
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

    n_bars = min(len(df) for df in candles.values())
    n_days = n_bars / BARS_PER_DAY
    print(f"\nUsable history: {n_bars} bars (~{n_days:.0f}d)")

    # Build window list
    windows = []
    train_start = 0
    while train_start + TRAIN_BARS + TEST_BARS <= n_bars:
        windows.append((train_start, train_start + TRAIN_BARS, train_start + TRAIN_BARS + TEST_BARS))
        train_start += STEP_BARS
    print(f"Windows: {len(windows)}")
    if not windows:
        print("Not enough history, exiting.")
        return

    # Run walk-forward
    print(f"\n{'─'*84}")
    print(f"{'#':>3} {'TrainRange':>14} {'TestRange':>14}  Best in-sample params         OOS result")
    print(f"{'─'*84}")

    oos_records = []
    t0 = time.time()
    for i, (s, m, e) in enumerate(windows, 1):
        train_slice = slice_dict(candles, s, m)
        test_slice = slice_dict(candles, m, e)

        # Find best params on TRAIN
        best = sweep_window(train_slice)
        if best is None:
            print(f"{i:>3}  bars {s:>5}-{m:<5}  bars {m:>5}-{e:<5}  no valid combo")
            continue

        # Apply to TEST (out-of-sample)
        oos = run_combo(test_slice, best["thresh"], best["tp_m"], best["sl_m"], best["risk"], best["cd"])

        in_sample_str = (
            f"th={best['thresh']:.0f} tp={best['tp_m']:.1f} sl={best['sl_m']:.2f} "
            f"cd={best['cd']:.0f} → IS ret={best['ret']:+5.1f}%"
        )
        oos_str = (
            f"OOS ret={oos['ret']:+6.2f}% PF={oos['pf']:.2f} WR={oos['wr']:.1f}% "
            f"trades={oos['trades']:>3} dd={oos['dd']:.1f}%"
        )
        print(f"{i:>3}  bars {s:>5}-{m:<5}  bars {m:>5}-{e:<5}  {in_sample_str}  | {oos_str}")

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
    print(f"\nCompleted in {elapsed:.1f}s")

    if not oos_records:
        print("No OOS results to summarise.")
        return

    # ── Summary ──
    print(f"\n{'═'*84}")
    print(f"  STITCHED OUT-OF-SAMPLE PERFORMANCE")
    print(f"{'═'*84}")
    df = pd.DataFrame(oos_records)
    avg_ret = df["oos_ret"].mean()
    sum_ret = df["oos_ret"].sum()  # rough — assumes equity rebases each window
    avg_pf = df["oos_pf"].mean()
    avg_wr = df["oos_wr"].mean()
    total_trades = df["oos_trades"].sum()
    worst_dd = df["oos_dd"].max()
    n_pos = (df["oos_ret"] > 0).sum()

    print(f"  Windows tested:     {len(df)}")
    print(f"  Profitable windows: {n_pos}/{len(df)}  ({n_pos/len(df)*100:.0f}%)")
    print(f"  Avg OOS return/wk:  {avg_ret:+.2f}%")
    print(f"  Sum OOS return:     {sum_ret:+.2f}%  (sum of weekly returns; ignores compounding)")
    print(f"  Avg OOS profit fac: {avg_pf:.2f}")
    print(f"  Avg OOS win rate:   {avg_wr:.1f}%")
    print(f"  Total OOS trades:   {total_trades}")
    print(f"  Worst window DD:    {worst_dd:.1f}%")

    # ── Param stability ──
    print(f"\n{'═'*84}")
    print(f"  PARAMETER STABILITY (how much does the 'best' setting jump around?)")
    print(f"{'═'*84}")
    for key in ["thresh", "tp_m", "sl_m", "cd"]:
        vals = [r["is_params"][key] for r in oos_records]
        unique = sorted(set(vals))
        modal = max(unique, key=vals.count)
        modal_share = vals.count(modal) / len(vals) * 100
        print(f"  {key:<8}: values picked = {vals}  | modal = {modal} ({modal_share:.0f}%)")

    # ── In-sample vs OOS gap (overfit detector) ──
    print(f"\n{'═'*84}")
    print(f"  IN-SAMPLE vs OUT-OF-SAMPLE GAP  (overfit detector)")
    print(f"{'═'*84}")
    avg_is = df["is_ret"].mean()
    print(f"  Avg in-sample return:  {avg_is:+.2f}%")
    print(f"  Avg out-of-sample:     {avg_ret:+.2f}%")
    gap = avg_is - avg_ret
    if avg_is != 0:
        decay = (avg_is - avg_ret) / abs(avg_is) * 100
        print(f"  Decay:                 {gap:+.2f} pts  ({decay:+.0f}% of in-sample edge lost)")
    if avg_ret > 0 and gap < avg_is * 0.6:
        verdict = "ROBUST  — OOS keeps most of the in-sample edge"
    elif avg_ret > 0:
        verdict = "OK      — OOS profitable but loses a lot of edge (some overfit)"
    elif avg_ret > -1.0:
        verdict = "WEAK    — OOS roughly flat; in-sample edge mostly luck"
    else:
        verdict = "FRAGILE — OOS negative; in-sample optimum is overfit"
    print(f"  Verdict:               {verdict}")
    print()


if __name__ == "__main__":
    main()
