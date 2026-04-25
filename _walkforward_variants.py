"""
A/B test of TP / breakeven-stop variants against the live baseline.

Question (from live MFE study):
  - Live baseline = entry_threshold=50, tp=4.0xATR, sl=1.75xATR, cd=3, no BE-stop.
  - Live data (n=34) suggests:
      * BE stop after +1.0 ATR favorable would have recovered ~38% of pnl
      * Tighter TP @ 3.0 ATR would have recovered ~41% of pnl
  - Does either hold up over the full ~208d / 10-coin history?

Methodology:
  - Run each variant ONCE over the full warehouse history (~208d, 10 coins).
  - Variants were not selected on this data (they came from live observation),
    so this is an out-of-sample test for them.
  - Same fee, same correlation gate, same risk_pct, same universe.

Variants:
  baseline  : tp=4.0 sl=1.75 be=0     (current live)
  varA_be1  : tp=4.0 sl=1.75 be=1.0   (breakeven stop after +1.0 ATR)
  varA_be15 : tp=4.0 sl=1.75 be=1.5
  varB_tp3  : tp=3.0 sl=1.75 be=0     (tighter TP)
  varB_tp25 : tp=2.5 sl=1.75 be=0
  varC_both : tp=3.0 sl=1.75 be=1.0   (both)
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd

from hyperliquid_api import HyperliquidAPI
from quant.backtest import BacktestConfig, run_backtest
from quant.engine import QuantConfig
import quant.backtest as bt

# Treat 1h candles as already-1h for the regime resampler
bt._resample_to_1h = lambda df: df.reset_index(drop=True)


COINS = QuantConfig().coins
LEV_MAP = QuantConfig().leverage_map
START_EQUITY = 200.0
INTERVAL = "1h"
TOTAL_BARS = 5000  # ~208d
BARS_PER_DAY = 24

# Live-deployed engine params (fixed across variants)
LIVE_THRESHOLD = 50
LIVE_SL = 1.75
LIVE_RISK = 0.5
LIVE_CD = 3

VARIANTS = [
    # (label, tp_mult, be_atr_trigger)
    ("baseline (live)",  4.0, 0.0),
    ("varA_be1.0",       4.0, 1.0),
    ("varA_be1.5",       4.0, 1.5),
    ("varB_tp3.0",       3.0, 0.0),
    ("varB_tp2.5",       2.5, 0.0),
    ("varC_tp3.0+be1.0", 3.0, 1.0),
    ("varC_tp3.5+be1.0", 3.5, 1.0),
]


def run_variant(candles: dict, label: str, tp_m: float, be_k: float) -> dict:
    cfg = BacktestConfig(
        coins=list(candles.keys()),
        start_equity=START_EQUITY,
        entry_threshold=LIVE_THRESHOLD,
        tp_atr_mult=tp_m,
        sl_atr_mult=LIVE_SL,
        risk_pct=LIVE_RISK,
        cooldown_bars=LIVE_CD,
        leverage_map=LEV_MAP,
        max_positions=len(candles),
        correlation_gate=True,
        be_atr_trigger=be_k,
    )
    trades, stats = run_backtest(candles, cfg)
    # Count exit reasons
    n = len(trades)
    n_tp = sum(1 for t in trades if t.exit_reason == "TP")
    n_sl = sum(1 for t in trades if t.exit_reason == "SL")
    n_eod = sum(1 for t in trades if t.exit_reason == "EOD")
    # be-stop "saves" = trades that armed BE and exited at SL (= ~entry, near-zero pnl)
    n_be_saves = sum(1 for t in trades if t.be_armed and t.exit_reason == "SL")
    return {
        "label": label,
        "tp_m": tp_m,
        "be_k": be_k,
        "trades": n,
        "ret": stats.get("total_return_pct", 0.0),
        "pf": stats.get("profit_factor", 0.0),
        "wr": stats.get("win_rate", 0.0),
        "dd": stats.get("max_drawdown_pct", 0.0),
        "final_eq": stats.get("final_equity", START_EQUITY),
        "tp_hits": n_tp,
        "sl_hits": n_sl,
        "eod": n_eod,
        "be_saves": n_be_saves,
        "tp_pct": n_tp / n * 100 if n else 0,
        "sl_pct": n_sl / n * 100 if n else 0,
    }


def slice_dict(candles, s, e):
    return {c: df.iloc[s:e].reset_index(drop=True) for c, df in candles.items()}


def main():
    api = HyperliquidAPI()
    print(f"\n{'='*100}")
    print("  TP / BE-STOP VARIANT A/B TEST  (1H, full available history)")
    print(f"  Universe: {COINS}")
    print(f"  Fixed: threshold={LIVE_THRESHOLD} sl={LIVE_SL} risk={LIVE_RISK}% cd={LIVE_CD}")
    print(f"{'='*100}\n")

    print("Fetching candles ...")
    candles = {}
    for coin in COINS:
        df = api.fetch_candles_snapshot(coin, interval=INTERVAL, limit=TOTAL_BARS)
        if df is None or df.empty:
            print(f"  {coin:<8}: SKIP")
            continue
        candles[coin] = df.reset_index(drop=True)
        print(f"  {coin:<8}: {len(df)} bars")

    if not candles:
        print("No data, exit.")
        return

    n_bars = min(len(df) for df in candles.values())
    n_days = n_bars / BARS_PER_DAY
    print(f"\nUsable history: {n_bars} bars (~{n_days:.0f}d)")

    print("\nFetching funding history ...")
    for coin, df in list(candles.items()):
        try:
            fdf = api.fetch_funding_history(coin, int(df["timestamp"].iloc[0]),
                                            int(df["timestamp"].iloc[-1]))
            if fdf is None or fdf.empty:
                df["funding"] = 0.0
                continue
            merged = pd.merge_asof(
                df.sort_values("timestamp"),
                fdf[["timestamp", "funding_rate"]].rename(
                    columns={"funding_rate": "funding"}).sort_values("timestamp"),
                on="timestamp", direction="backward",
            )
            merged["funding"] = merged["funding"].fillna(0.0)
            candles[coin] = merged.reset_index(drop=True)
        except Exception as e:
            df["funding"] = 0.0
            print(f"  {coin}: funding error {e}")

    # =========================================
    # Pass 1 : Full-history aggregate per variant
    # =========================================
    print(f"\n{'='*100}")
    print("  PASS 1 -- Full-history aggregate per variant")
    print(f"{'='*100}")
    print(f"{'variant':<22}{'trades':>8}{'ret%':>9}{'PF':>7}{'WR%':>7}{'DD%':>7}"
          f"{'TP%':>7}{'SL%':>7}{'BE_saves':>10}{'final_eq':>11}")
    rows = []
    t0 = time.time()
    for label, tp_m, be_k in VARIANTS:
        r = run_variant(candles, label, tp_m, be_k)
        rows.append(r)
        print(f"{r['label']:<22}{r['trades']:>8}{r['ret']:>+9.2f}{r['pf']:>7.2f}"
              f"{r['wr']:>7.1f}{r['dd']:>7.1f}{r['tp_pct']:>7.1f}{r['sl_pct']:>7.1f}"
              f"{r['be_saves']:>10}{r['final_eq']:>11.2f}")
    print(f"\nPass 1 elapsed: {time.time()-t0:.1f}s")

    base = rows[0]
    print(f"\n{'-'*100}")
    print(f"Δ vs baseline ({base['label']}, ret={base['ret']:+.2f}%, final=${base['final_eq']:.2f}):")
    print(f"-"*100)
    for r in rows[1:]:
        d_ret = r["ret"] - base["ret"]
        d_eq = r["final_eq"] - base["final_eq"]
        d_pf = r["pf"] - base["pf"]
        verdict = "BETTER" if d_ret > 0 else "worse "
        print(f"  {verdict}  {r['label']:<22}  Δret={d_ret:+6.2f}%  Δeq=${d_eq:+6.2f}  "
              f"ΔPF={d_pf:+5.2f}  trades={r['trades']}")

    # =========================================
    # Pass 2 : Per-window OOS comparison (10 x 14d windows)
    # =========================================
    test_bars = 14 * BARS_PER_DAY
    n_windows = n_bars // test_bars
    print(f"\n{'='*100}")
    print(f"  PASS 2 -- Per-window comparison ({n_windows} non-overlapping {test_bars//BARS_PER_DAY}d windows)")
    print(f"{'='*100}")
    print(f"  Counts how many windows each variant beats baseline.")
    print()
    header = f"{'window':>7} " + " ".join(f"{v[0][:14]:>15}" for v in VARIANTS)
    print(header)
    print("-" * len(header))
    per_window: list[dict] = []
    for w in range(n_windows):
        s = w * test_bars
        e = s + test_bars
        win_slice = slice_dict(candles, s, e)
        row = {"window": w + 1}
        line = f"{w+1:>7} "
        for label, tp_m, be_k in VARIANTS:
            try:
                r = run_variant(win_slice, label, tp_m, be_k)
                row[label] = r["ret"]
                line += f" {r['ret']:>+14.2f}"
            except Exception:
                row[label] = float("nan")
                line += f" {'err':>14}"
        per_window.append(row)
        print(line)

    print(f"\n{'='*100}")
    print(f"  WINDOW SCORECARD vs baseline")
    print(f"{'='*100}")
    print(f"{'variant':<22}{'wins':>6}{'ties':>6}{'losses':>8}{'avg_Δret':>11}"
          f"{'profitable_wins':>17}")
    for label, _, _ in VARIANTS:
        if label == base["label"]:
            continue
        wins = ties = losses = 0
        deltas = []
        prof = 0
        for row in per_window:
            d = row[label] - row[base["label"]]
            if d > 0.05: wins += 1
            elif d < -0.05: losses += 1
            else: ties += 1
            deltas.append(d)
            if row[label] > 0: prof += 1
        avg_d = sum(deltas) / len(deltas) if deltas else 0
        print(f"  {label:<22}{wins:>4}{ties:>6}{losses:>8}{avg_d:>+11.2f}"
              f"{prof:>10}/{n_windows}")

    print(f"\n{'='*100}")
    print("  Decision rule reminder:")
    print("  Deploy a variant only if BOTH hold:")
    print(f"   (i) full-history Δret >= 0  AND  ΔPF >= 0")
    print(f"  (ii) wins-vs-baseline > losses-vs-baseline across the {n_windows} windows")
    print(f"{'='*100}\n")


if __name__ == "__main__":
    main()
