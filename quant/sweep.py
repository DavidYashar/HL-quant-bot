"""Parameter sweep — find the best quant settings across many combinations.

Tests variations of: entry threshold, TP/SL multipliers, risk %.
Outputs a ranked table of all combinations.

Usage:
    python -m quant.sweep
"""

from __future__ import annotations

import sys
import time
from itertools import product
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from quant.backtest import BacktestConfig, run_backtest


def main():
    # ── Fetch candles once, reuse for all runs ──
    from hyperliquid_api import HyperliquidAPI
    api = HyperliquidAPI()

    coins = ["BTC", "ETH", "HYPE", "TON", "ASTER", "NEAR", "LINK", "TAO", "ENA", "XPL"]
    limit = 5000

    print("Fetching candles (once)...")
    candles = {}
    for coin in coins:
        try:
            df = api.fetch_candles_snapshot(coin, interval="15m", limit=limit)
            if not df.empty:
                candles[coin] = df
                print(f"  {coin}: {len(df)} bars")
        except Exception as e:
            print(f"  {coin}: FAILED ({e})")

    if not candles:
        print("No data. Exiting.")
        return

    # ── Parameter grid (focused around sweet spot) ──
    thresholds = [45, 48, 50, 53, 55]
    tp_mults = [3.0, 3.5, 4.0]
    sl_mults = [1.75, 2.0, 2.25]
    risk_pcts = [0.5, 0.75]
    cooldowns = [6, 8, 10, 12]

    combos = list(product(thresholds, tp_mults, sl_mults, risk_pcts, cooldowns))
    print(f"\nRunning {len(combos)} parameter combinations...\n")

    results = []
    t0 = time.time()

    for idx, (thresh, tp_m, sl_m, risk, cd) in enumerate(combos, 1):
        cfg = BacktestConfig(
            coins=coins,
            start_equity=200.0,
            entry_threshold=thresh,
            tp_atr_mult=tp_m,
            sl_atr_mult=sl_m,
            risk_pct=risk,
            cooldown_bars=cd,
        )

        trades, stats = run_backtest(candles, cfg)

        results.append({
            "threshold": thresh,
            "tp_mult": tp_m,
            "sl_mult": sl_m,
            "risk_pct": risk,
            "cooldown": cd,
            "trades": stats.get("total_trades", 0),
            "win_rate": stats.get("win_rate", 0),
            "pf": stats.get("profit_factor", 0),
            "sharpe": stats.get("sharpe", 0),
            "return_pct": stats.get("total_return_pct", 0),
            "final_eq": stats.get("final_equity", 0),
            "max_dd": stats.get("max_drawdown_pct", 0),
            "consec_L": stats.get("max_consec_losses", 0),
            "per_day": stats.get("trades_per_day", 0),
        })

        if idx % 20 == 0:
            elapsed = time.time() - t0
            print(f"  {idx}/{len(combos)} done ({elapsed:.1f}s)")

    elapsed = time.time() - t0
    print(f"\nAll {len(combos)} runs complete in {elapsed:.1f}s\n")

    # ── Rank results ──
    df = pd.DataFrame(results)

    # Filter: at least 20 trades for statistical relevance
    df = df[df["trades"] >= 20].copy()

    if df.empty:
        print("No combinations produced enough trades.")
        return

    # Sort by return %, then by profit factor
    df = df.sort_values(["return_pct", "pf"], ascending=[False, False]).reset_index(drop=True)

    # ── Print top 20 ──
    print(f"{'=' * 100}")
    print(f"  TOP 20 PARAMETER COMBINATIONS (out of {len(df)} with >=20 trades)")
    print(f"{'=' * 100}")
    print(f"  {'#':>3} {'Thresh':>7} {'TPx':>5} {'SLx':>5} {'Risk%':>6} {'CD':>3} {'Trades':>7} {'WR%':>6} {'PF':>6} "
          f"{'Sharpe':>7} {'Return%':>9} {'FinalEq':>9} {'MaxDD%':>7} {'CL':>4} {'T/day':>6}")
    print(f"  {'-' * 100}")

    for i, row in df.head(20).iterrows():
        marker = " *" if row["return_pct"] > 0 else "  "
        print(f"{marker}{i + 1:>2} {row['threshold']:>7} {row['tp_mult']:>5.1f} {row['sl_mult']:>5.1f} "
              f"{row['risk_pct']:>6.1f} {row['cooldown']:>3.0f} {row['trades']:>7.0f} {row['win_rate']:>5.1f}% {row['pf']:>5.2f} "
              f"{row['sharpe']:>7.2f} {row['return_pct']:>+8.1f}% ${row['final_eq']:>8.2f} "
              f"{row['max_dd']:>6.1f}% {row['consec_L']:>3.0f} {row['per_day']:>5.1f}")

    # ── Print bottom 5 (worst) for reference ──
    print(f"\n  WORST 5:")
    print(f"  {'-' * 100}")
    for i, row in df.tail(5).iterrows():
        print(f"  {i + 1:>3} {row['threshold']:>7} {row['tp_mult']:>5.1f} {row['sl_mult']:>5.1f} "
              f"{row['risk_pct']:>6.1f} {row['cooldown']:>3.0f} {row['trades']:>7.0f} {row['win_rate']:>5.1f}% {row['pf']:>5.2f} "
              f"{row['sharpe']:>7.2f} {row['return_pct']:>+8.1f}% ${row['final_eq']:>8.2f} "
              f"{row['max_dd']:>6.1f}% {row['consec_L']:>3.0f} {row['per_day']:>5.1f}")

    # ── Best profitable combo details ──
    profitable = df[df["return_pct"] > 0]
    if not profitable.empty:
        best = profitable.iloc[0]
        print(f"\n{'=' * 100}")
        print(f"  * BEST PROFITABLE CONFIGURATION:")
        print(f"    Entry Threshold: {best['threshold']:.0f}")
        print(f"    TP Multiplier:   {best['tp_mult']:.1f}x ATR")
        print(f"    SL Multiplier:   {best['sl_mult']:.1f}x ATR")
        print(f"    Risk per Trade:  {best['risk_pct']:.1f}%")
        print(f"    Cooldown Bars:   {best['cooldown']:.0f}")
        print(f"    R:R Ratio:       {best['tp_mult'] / best['sl_mult']:.2f}:1")
        print(f"    Win Rate:        {best['win_rate']:.1f}%")
        print(f"    Profit Factor:   {best['pf']:.2f}")
        print(f"    Return:          {best['return_pct']:+.1f}%  (${200:.2f} → ${best['final_eq']:.2f})")
        print(f"    Max Drawdown:    {best['max_dd']:.1f}%")
        print(f"    Trades:          {best['trades']:.0f} ({best['per_day']:.1f}/day)")
        print(f"{'=' * 100}\n")
    else:
        print(f"\n  No profitable combinations found. Consider adjusting factor weights or normalisations.\n")


if __name__ == "__main__":
    main()
