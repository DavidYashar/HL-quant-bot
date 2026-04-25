"""
Investigation: should we add xyz:CL (WTI) and xyz:BRENTOIL to the bot?

Three concrete questions to answer with data, not opinion:

  Q1. DATA AVAILABILITY
      Can we fetch enough candle history from /info {dex:'xyz'} to backtest?
      Hyperliquid returns ~5000 bars max per call -> ~208d on 1H.

  Q2. CORRELATION WITH BTC/ETH
      The user claims oil is INVERSE to BTC/ETH. True over our window?
      Compute Pearson on 1H log returns. We want |rho| <= 0.2 (uncorrelated)
      or rho < -0.3 (genuinely inverse) for it to be a useful diversifier.
      Anything in [-0.3, +0.3] just adds noise; > +0.3 means it tracks crypto
      and is redundant.

  Q3. STRATEGY EDGE
      Run the EXACT live strategy (1H, threshold=50, tp=4.0, sl=1.75, cd=3,
      risk=0.5%) on each oil market over the available history.
      Edge requires: positive return, PF > 1.0, enough trades to be meaningful.

Read-only. No orders, no DB writes.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
import numpy as np
import requests

from config import Config
from quant.backtest import BacktestConfig, run_backtest
from quant.engine import QuantConfig
import quant.backtest as bt

# Treat 1h candles as already-1h (same trick as walk-forward scripts)
bt._resample_to_1h = lambda df: df.reset_index(drop=True)


XYZ_DEX = "xyz"
OIL_SYMBOLS = ["CL", "BRENTOIL"]   # bare names within the xyz dex
INTERVAL = "1h"
LIMIT = 5000                       # ~208d


def post_info(payload: dict, timeout: float = 10.0) -> dict:
    """Direct REST. We don't go through HyperliquidAPI because that class
    pre-fetches the default-dex meta on init, which we don't need here."""
    r = requests.post(Config.INFO_URL, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


# ────────────────────────────────────────────────────────────
# Q1 helpers
# ────────────────────────────────────────────────────────────

def list_xyz_universe() -> list[dict]:
    """Pull metaAndAssetCtxs for xyz dex."""
    data = post_info({"type": "metaAndAssetCtxs", "dex": XYZ_DEX})
    if not isinstance(data, list) or len(data) != 2:
        return []
    meta, ctxs = data
    universe = meta.get("universe", [])
    rows = []
    for u, c in zip(universe, ctxs):
        rows.append({
            "name": u.get("name"),
            "max_lev": u.get("maxLeverage"),
            "mark": float(c.get("markPx", 0) or 0),
            "oi": float(c.get("openInterest", 0) or 0),
            "vol_24h": float(c.get("dayNtlVlm", 0) or 0),
            "funding": float(c.get("funding", 0) or 0),
        })
    return rows


def fetch_xyz_candles(symbol: str, interval: str = INTERVAL, limit: int = LIMIT) -> pd.DataFrame:
    """Fetch candles for an xyz market. Symbol is bare (e.g. 'CL'); the API
    expects coin='xyz:CL' here."""
    coin = f"{XYZ_DEX}:{symbol}"
    end_ms = int(time.time() * 1000)
    # Each 1h bar is 3.6e6 ms, ask for a window covering 'limit' bars.
    span_ms = limit * 60 * 60 * 1000
    start_ms = end_ms - span_ms
    payload = {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    }
    data = post_info(payload, timeout=20.0)
    if not isinstance(data, list) or not data:
        return pd.DataFrame()
    rows = []
    for c in data:
        rows.append({
            "timestamp": int(c.get("t", 0)),
            "open": float(c.get("o", 0)),
            "high": float(c.get("h", 0)),
            "low": float(c.get("l", 0)),
            "close": float(c.get("c", 0)),
            "volume": float(c.get("v", 0)),
        })
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def fetch_default_candles(coin: str, interval: str = INTERVAL, limit: int = LIMIT) -> pd.DataFrame:
    """Fetch candles for a default-dex coin (BTC/ETH). No dex param."""
    end_ms = int(time.time() * 1000)
    span_ms = limit * 60 * 60 * 1000
    start_ms = end_ms - span_ms
    payload = {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    }
    data = post_info(payload, timeout=20.0)
    rows = []
    for c in data:
        rows.append({
            "timestamp": int(c.get("t", 0)),
            "open": float(c.get("o", 0)),
            "high": float(c.get("h", 0)),
            "low": float(c.get("l", 0)),
            "close": float(c.get("c", 0)),
            "volume": float(c.get("v", 0)),
        })
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


# ────────────────────────────────────────────────────────────
# Q3: strategy backtest
# ────────────────────────────────────────────────────────────

def backtest_one(coin_label: str, df: pd.DataFrame, max_lev: int) -> dict:
    """Run the LIVE strategy params on a single coin's 1H series."""
    # The backtester expects coin keys; we pass coin_label as the key.
    cfg = BacktestConfig(
        coins=[coin_label],
        start_equity=200.0,
        entry_threshold=50,
        tp_atr_mult=4.0,
        sl_atr_mult=1.75,
        risk_pct=0.5,
        cooldown_bars=3,
        leverage_map={coin_label: int(max_lev)},
        max_positions=1,
        correlation_gate=False,   # only one coin
    )
    df = df.copy()
    df["funding"] = 0.0  # no funding plumbing for xyz here
    candles = {coin_label: df}
    trades, stats = run_backtest(candles, cfg)
    n = len(trades)
    n_tp = sum(1 for t in trades if t.exit_reason == "TP")
    n_sl = sum(1 for t in trades if t.exit_reason == "SL")
    return {
        "coin": coin_label,
        "trades": n,
        "ret": stats.get("total_return_pct", 0.0),
        "pf": stats.get("profit_factor", 0.0),
        "wr": stats.get("win_rate", 0.0),
        "dd": stats.get("max_drawdown_pct", 0.0),
        "final_eq": stats.get("final_equity", 200.0),
        "tp_hits": n_tp,
        "sl_hits": n_sl,
    }


# ────────────────────────────────────────────────────────────
# Main
# ────────────────────────────────────────────────────────────

def fmt_ts(ms: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000))


def main():
    print("="*100)
    print("  XYZ DEX OIL INVESTIGATION  (read-only, no orders, no DB)")
    print("="*100)

    # ─── Q1: data availability ───
    print("\n--- Q1. DATA AVAILABILITY ---")
    print("\n[1a] xyz dex universe + 24h volume / OI for all listed oil-related markets:")
    universe = list_xyz_universe()
    if not universe:
        print("  ERROR: empty universe response from xyz dex.")
        return
    name_to_lev = {u["name"]: u["max_lev"] for u in universe}
    targets = [u for u in universe if u["name"] in
               ("CL", "BRENTOIL", "BRENT", "WTI", "NATGAS", "GOLD", "SILVER", "SP500")]
    print(f"  {'symbol':<12}{'max_lev':>9}{'mark':>14}{'oi_usd':>16}{'vol_24h_usd':>18}{'fund/h%':>10}")
    for u in sorted(targets, key=lambda x: -x["vol_24h"]):
        oi_ntl = u["oi"] * u["mark"]
        print(f"  {u['name']:<12}{u['max_lev']:>9}{u['mark']:>14,.4f}"
              f"{oi_ntl:>16,.0f}{u['vol_24h']:>18,.0f}{u['funding']*100:>10.4f}")

    print("\n[1b] Candle history depth (1H) for our two oil targets:")
    candles: dict[str, pd.DataFrame] = {}
    for sym in OIL_SYMBOLS:
        df = fetch_xyz_candles(sym)
        if df.empty:
            print(f"  xyz:{sym:<10}: NO DATA returned")
            continue
        candles[f"xyz:{sym}"] = df
        days = (df["timestamp"].iloc[-1] - df["timestamp"].iloc[0]) / 86400000
        print(f"  xyz:{sym:<10}: {len(df):>5} bars  "
              f"{fmt_ts(int(df['timestamp'].iloc[0]))}  ->  {fmt_ts(int(df['timestamp'].iloc[-1]))}  "
              f"(~{days:.1f}d)")

    if not candles:
        print("\nNo oil candles, abort.")
        return

    # ─── Q2: correlation with BTC and ETH ───
    print("\n--- Q2. CORRELATION WITH BTC / ETH ---")
    btc = fetch_default_candles("BTC")
    eth = fetch_default_candles("ETH")
    if btc.empty or eth.empty:
        print("  could not fetch BTC/ETH for correlation, skipping Q2.")
    else:
        print(f"  BTC bars: {len(btc)}   ETH bars: {len(eth)}")
        # Resample everything to 1H close, align on timestamp, log returns
        def log_ret(df): return np.log(df["close"] / df["close"].shift(1))

        ref = pd.DataFrame({"timestamp": btc["timestamp"], "btc": log_ret(btc), "eth": log_ret(eth)})
        for label, df in candles.items():
            ref = ref.merge(
                pd.DataFrame({"timestamp": df["timestamp"], label: log_ret(df)}),
                on="timestamp", how="inner",
            )
        ref = ref.dropna()
        n = len(ref)
        print(f"  aligned bars: {n}  ({n/24:.0f}d overlap)\n")
        print(f"  {'pair':<28}{'pearson_rho':>14}{'verdict':>22}")
        for label in candles.keys():
            for ref_name in ["btc", "eth"]:
                rho = ref[label].corr(ref[ref_name])
                if rho < -0.3:
                    v = "INVERSE  (great)"
                elif rho < -0.1:
                    v = "weakly inverse"
                elif rho < 0.1:
                    v = "uncorrelated  (good)"
                elif rho < 0.3:
                    v = "weakly co-moving"
                else:
                    v = "CO-MOVING (redundant)"
                print(f"  {label} vs {ref_name.upper():<5}{'':<14}{rho:>+14.3f}{v:>22}")

        # Rolling 30d (720 bar) correlation - check stability
        print("\n  Rolling 30-day correlation (BTC vs each, last 5 windows):")
        for label in candles.keys():
            roll = ref[label].rolling(720).corr(ref["btc"]).dropna()
            if len(roll) < 5:
                continue
            recent = roll.iloc[::max(1, len(roll)//5)].head(5)
            vals = " ".join(f"{v:+.2f}" for v in recent.values)
            print(f"    {label} vs BTC: [{vals}]   mean={roll.mean():+.2f}  std={roll.std():.2f}")

    # ─── Q3: strategy edge ───
    print("\n--- Q3. STRATEGY EDGE  (live params: th=50, tp=4.0, sl=1.75, cd=3, risk=0.5%) ---")
    print(f"  {'coin':<14}{'bars':>6}{'trades':>8}{'ret%':>9}{'PF':>7}{'WR%':>7}"
          f"{'DD%':>7}{'TP_hits':>9}{'SL_hits':>9}{'final_eq':>11}")
    for label, df in candles.items():
        sym = label.split(":")[1]
        max_lev = min(int(name_to_lev.get(sym, 20)), 20)  # cap at 20 like the bot does
        try:
            r = backtest_one(label, df, max_lev)
            print(f"  {r['coin']:<14}{len(df):>6}{r['trades']:>8}{r['ret']:>+9.2f}"
                  f"{r['pf']:>7.2f}{r['wr']:>7.1f}{r['dd']:>7.1f}"
                  f"{r['tp_hits']:>9}{r['sl_hits']:>9}{r['final_eq']:>11.2f}")
        except Exception as e:
            print(f"  {label}: ERROR {e}")

    # As a sanity reference, run BTC under the same single-coin config so we
    # can compare oil performance to a known crypto on the same engine.
    print("\n  Reference: same engine on BTC alone (same window):")
    if not btc.empty:
        try:
            btc2 = btc.copy()
            r = backtest_one("BTC", btc2, 20)
            print(f"  {r['coin']:<14}{len(btc):>6}{r['trades']:>8}{r['ret']:>+9.2f}"
                  f"{r['pf']:>7.2f}{r['wr']:>7.1f}{r['dd']:>7.1f}"
                  f"{r['tp_hits']:>9}{r['sl_hits']:>9}{r['final_eq']:>11.2f}")
        except Exception as e:
            print(f"  BTC ref: ERROR {e}")

    print("\n" + "="*100)
    print("  Decision rule:")
    print("   - If correlation with BTC/ETH is in [-0.3, +0.3] -> diversifier candidate")
    print("   - AND single-coin backtest shows ret > 0 AND PF > 1.0 with >= 30 trades")
    print("   - THEN it's worth the engineering investment + funds transfer")
    print("="*100)


if __name__ == "__main__":
    main()
