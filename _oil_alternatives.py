"""flx:OIL strategy alternatives:
   (A) Wider SL to ride out microstructure wicks.
   (B) Inverse-BTC overlay: enter flx:OIL opposite to BTC's RSI extreme.
   (C) Combine: when BTC RSI extreme + flx:OIL aligned -> trade.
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
INTERVAL = "1h"
LEV = 15
START = 50.0


def fetch(coin):
    api = HyperliquidAPI()
    return api.fetch_candles_snapshot(coin, interval=INTERVAL, limit=5000)


def run_one(df, th, tp, sl, cd, risk):
    cfg = BacktestConfig(
        coins=[COIN], start_equity=START,
        entry_threshold=th, tp_atr_mult=tp, sl_atr_mult=sl,
        risk_pct=risk, cooldown_bars=cd,
        leverage_map={COIN: LEV}, max_positions=1, correlation_gate=False,
    )
    df2 = df.copy()
    df2["funding"] = 0.0
    trades, stats = run_backtest({COIN: df2}, cfg)
    return dict(
        trades=stats.get("total_trades", 0),
        ret=stats.get("total_return_pct", 0.0),
        pf=stats.get("profit_factor", 0.0),
        wr=stats.get("win_rate", 0.0),
        dd=stats.get("max_drawdown_pct", 0.0),
    )


def main():
    print("=" * 100)
    print(f"  ALTERNATIVE STRATEGIES on {COIN}")
    print("=" * 100)

    df = fetch(COIN)
    print(f"\n  bars: {len(df)} (~{len(df)/24:.1f}d)")

    # ── (A) Wider SL grid ──
    print("\n[A] Wider SL grid (theory: thin book = more wick noise = wider SL needed)")
    print(f"  {'th':>3}{'tp':>5}{'sl':>5}{'cd':>4}{'risk':>6}{'trades':>8}{'ret%':>9}{'PF':>7}{'WR%':>7}{'DD%':>7}")
    rows = []
    for th, tp, sl, cd, risk in product([45, 48, 50, 53], [3.5, 4.0, 5.0, 6.0],
                                          [2.0, 2.5, 3.0, 3.5, 4.0], [3, 6], [1.0, 2.0]):
        r = run_one(df, th, tp, sl, cd, risk)
        if r["trades"] >= 8:
            r.update(th=th, tp=tp, sl=sl, cd=cd, risk=risk)
            rows.append(r)
    rows.sort(key=lambda r: (-r["ret"], -r["pf"]))
    for r in rows[:12]:
        print(f"  {r['th']:>3}{r['tp']:>5.1f}{r['sl']:>5.2f}{r['cd']:>4}{r['risk']:>6.1f}"
              f"{r['trades']:>8}{r['ret']:>+9.2f}{r['pf']:>7.2f}{r['wr']:>7.1f}{r['dd']:>7.1f}")

    if rows:
        best = rows[0]
        # WF check
        BARS = 24
        TRAIN, TEST, STEP = 30 * BARS, 10 * BARS, 10 * BARS
        starts = list(range(0, len(df) - TRAIN - TEST + 1, STEP))
        oos = []
        for s in starts:
            seg = df.iloc[s + TRAIN: s + TRAIN + TEST].reset_index(drop=True)
            r = run_one(seg, best["th"], best["tp"], best["sl"], best["cd"], best["risk"])
            oos.append(r["ret"])
        wins = sum(1 for x in oos if x > 0)
        print(f"\n  WF best ({best['th']},{best['tp']},{best['sl']},cd={best['cd']},r={best['risk']}): "
              f"wins={wins}/{len(oos)}  avg_oos={float(np.mean(oos)):+.2f}%  sum={float(np.sum(oos)):+.2f}%")

    # ── (B) Inverse-BTC overlay ──
    print("\n[B] Inverse-BTC overlay")
    print("    Rule: when BTC RSI(14, 1H) crosses < 30 (oversold) -> go SHORT flx:OIL")
    print("          when BTC RSI(14, 1H) crosses > 70 (overbought) -> go LONG flx:OIL")
    print("    Exit on TP/SL or after HOLD bars.")
    print("    Theory: flx:OIL inverse-correlated to BTC, so BTC oversold = oil bid ahead.")

    btc = fetch("BTC")
    if btc.empty:
        print("  no BTC candles, skip")
    else:
        # Align by timestamp
        m = pd.merge(
            df[["timestamp", "open", "high", "low", "close"]].rename(
                columns={"open": "o_oil", "high": "h_oil", "low": "l_oil", "close": "c_oil"}),
            btc[["timestamp", "close"]].rename(columns={"close": "c_btc"}),
            on="timestamp", how="inner",
        ).reset_index(drop=True)

        # Compute BTC RSI(14)
        delta = m["c_btc"].diff()
        up = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
        down = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
        m["rsi_btc"] = 100 - 100 / (1 + up / down.replace(0, np.nan))

        for hold, sl_pct, tp_pct in [(6, 0.015, 0.025), (12, 0.02, 0.04),
                                       (24, 0.025, 0.05), (24, 0.03, 0.06),
                                       (48, 0.03, 0.06)]:
            equity = START
            trades_list = []
            i = 14  # warmup
            while i < len(m) - 1:
                rsi_now = m["rsi_btc"].iloc[i]
                rsi_prev = m["rsi_btc"].iloc[i - 1]
                side = None
                if rsi_prev >= 30 and rsi_now < 30:
                    side = "long"     # BTC oversold -> oil up (inverse)
                elif rsi_prev <= 70 and rsi_now > 70:
                    side = "short"    # BTC overbought -> oil down
                if side is None:
                    i += 1
                    continue
                entry_px = float(m["c_oil"].iloc[i])
                end_i = min(i + hold, len(m) - 1)
                exit_px = float(m["c_oil"].iloc[end_i])
                hit = "TIME"
                if side == "long":
                    sl_px = entry_px * (1 - sl_pct)
                    tp_px = entry_px * (1 + tp_pct)
                    for j in range(i + 1, end_i + 1):
                        lo = float(m["l_oil"].iloc[j])
                        hi = float(m["h_oil"].iloc[j])
                        if lo <= sl_px:
                            exit_px = sl_px; hit = "SL"; end_i = j; break
                        if hi >= tp_px:
                            exit_px = tp_px; hit = "TP"; end_i = j; break
                    pnl_pct = (exit_px / entry_px - 1) * LEV
                else:
                    sl_px = entry_px * (1 + sl_pct)
                    tp_px = entry_px * (1 - tp_pct)
                    for j in range(i + 1, end_i + 1):
                        lo = float(m["l_oil"].iloc[j])
                        hi = float(m["h_oil"].iloc[j])
                        if hi >= sl_px:
                            exit_px = sl_px; hit = "SL"; end_i = j; break
                        if lo <= tp_px:
                            exit_px = tp_px; hit = "TP"; end_i = j; break
                    pnl_pct = (entry_px / exit_px - 1) * LEV
                # risk 5% of equity per trade
                risk_dollars = equity * 0.05
                pnl_dollars = risk_dollars * (pnl_pct / sl_pct)  # scaled to risk
                equity += pnl_dollars
                trades_list.append((side, hit, pnl_pct))
                i = end_i + 1   # cooldown till exit
            n = len(trades_list)
            wins = sum(1 for _, _, p in trades_list if p > 0)
            tps = sum(1 for _, h, _ in trades_list if h == "TP")
            sls = sum(1 for _, h, _ in trades_list if h == "SL")
            ret = (equity / START - 1) * 100
            print(f"   hold={hold:>2}h  sl={sl_pct*100:>4.1f}%  tp={tp_pct*100:>4.1f}%  "
                  f"trades={n:>3}  WR={wins/max(n,1)*100:>5.1f}%  TP={tps:>3}  SL={sls:>3}  "
                  f"ret={ret:>+6.2f}%  final=${equity:.2f}")

    print("\n" + "=" * 100)


if __name__ == "__main__":
    main()
