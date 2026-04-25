"""Probe the flx builder dex for OIL perp."""
from __future__ import annotations
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import requests
import pandas as pd
import numpy as np
from config import Config
from quant.backtest import BacktestConfig, run_backtest
import quant.backtest as bt
bt._resample_to_1h = lambda df: df.reset_index(drop=True)

P = Config.INFO_URL


def post(payload, timeout=15.0):
    r = requests.post(P, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_candles(coin, limit=5000):
    end = int(time.time() * 1000)
    start = end - limit * 3600 * 1000
    d = post({"type": "candleSnapshot",
              "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": end}}, timeout=20)
    rows = []
    for c in d or []:
        rows.append({"timestamp": int(c["t"]), "open": float(c["o"]), "high": float(c["h"]),
                     "low": float(c["l"]), "close": float(c["c"]), "volume": float(c["v"])})
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def fmt(ms): return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms/1000))


def main():
    print("=" * 90)
    print("  flx builder dex probe")
    print("=" * 90)

    # universe
    try:
        r = post({"type": "metaAndAssetCtxs", "dex": "flx"})
    except Exception as e:
        print(f"flx dex universe error: {e}")
        return
    if not (isinstance(r, list) and len(r) == 2):
        print(f"unexpected universe response: {r}")
        return
    meta, ctxs = r
    print(f"\nflx markets: {len(meta.get('universe', []))}")
    print(f"\n  {'name':<14}{'lev':>5}{'mark':>14}{'oi_usd':>16}{'vol_24h_usd':>16}{'fund/h%':>10}")
    name_to_lev = {}
    for u, c in zip(meta["universe"], ctxs):
        nm = u["name"]; lev = u.get("maxLeverage")
        mark = float(c.get("markPx") or 0); oi = float(c.get("openInterest") or 0)
        vol = float(c.get("dayNtlVlm") or 0); f = float(c.get("funding") or 0)
        name_to_lev[nm] = lev
        print(f"  {nm:<14}{str(lev):>5}{mark:>14,.4f}{oi*mark:>16,.0f}{vol:>16,.0f}{f*100:>10.4f}")

    # candles for flx:OIL (and try a few alternates)
    print("\n--- candle probes ---")
    found = None
    for coin in ["flx:OIL", "flx:OILUSD"]:
        try:
            df = fetch_candles(coin)
        except Exception as e:
            print(f"  {coin}: ERR {e}")
            continue
        if df.empty:
            print(f"  {coin}: no bars")
            continue
        days = (df["timestamp"].iloc[-1] - df["timestamp"].iloc[0]) / 86400000
        print(f"  {coin}: {len(df)} bars   {fmt(int(df['timestamp'].iloc[0]))}  ->  {fmt(int(df['timestamp'].iloc[-1]))}  (~{days:.1f}d)   last_close={df['close'].iloc[-1]:.4f}")
        if found is None:
            found = (coin, df)

    if not found:
        print("\nNo flx:OIL candles. Stop here.")
        return
    oil_label, oil_df = found

    # compare to xyz:CL
    print(f"\n--- {oil_label} vs xyz:CL (do they track the same underlying?) ---")
    try:
        cl_df = fetch_candles("xyz:CL")
    except Exception as e:
        print(f"  xyz:CL fetch err: {e}")
        cl_df = pd.DataFrame()
    if not cl_df.empty:
        m = pd.merge(
            oil_df[["timestamp", "close"]].rename(columns={"close": "oil"}),
            cl_df[["timestamp", "close"]].rename(columns={"close": "cl"}),
            on="timestamp", how="inner",
        )
        if not m.empty:
            m["oil_r"] = np.log(m["oil"]).diff()
            m["cl_r"] = np.log(m["cl"]).diff()
            print(f"  overlap bars: {len(m)} (~{len(m)/24:.1f}d)")
            print(f"  price-level Pearson rho     = {m['oil'].corr(m['cl']):+.4f}")
            print(f"  1H log-return Pearson rho   = {m['oil_r'].corr(m['cl_r']):+.4f}")
            ratio = (m["oil"] / m["cl"])
            print(f"  ratio oil/cl  mean={ratio.mean():.4f}  std={ratio.std():.4f}  min={ratio.min():.4f}  max={ratio.max():.4f}")
        else:
            print("  no timestamp overlap")

    # vs BTC / ETH (diversifier)
    print(f"\n--- {oil_label} vs BTC / ETH ---")
    btc = fetch_candles("BTC"); eth = fetch_candles("ETH")
    df = pd.DataFrame({"timestamp": btc["timestamp"],
                       "btc": np.log(btc["close"]).diff(),
                       "eth": np.log(eth["close"]).diff()})
    df = df.merge(pd.DataFrame({"timestamp": oil_df["timestamp"],
                                "oil": np.log(oil_df["close"]).diff()}),
                  on="timestamp", how="inner").dropna()
    print(f"  aligned bars: {len(df)}  (~{len(df)/24:.0f}d)")
    if len(df) > 50:
        print(f"  {oil_label} vs BTC  rho = {df['oil'].corr(df['btc']):+.3f}")
        print(f"  {oil_label} vs ETH  rho = {df['oil'].corr(df['eth']):+.3f}")
        if len(df) >= 720:
            roll = df["oil"].rolling(720).corr(df["btc"]).dropna()
            recent = roll.iloc[::max(1, len(roll)//5)].head(5)
            print(f"  rolling 30d vs BTC: [{' '.join(f'{v:+.2f}' for v in recent.values)}]   mean={roll.mean():+.2f}  std={roll.std():.2f}")

    # strategy edge
    print(f"\n--- strategy edge on {oil_label} (live params) ---")
    sym = oil_label.split(":")[1]
    lev = min(int(name_to_lev.get(sym) or 20), 20)
    cfg = BacktestConfig(
        coins=[oil_label], start_equity=200.0,
        entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75, risk_pct=0.5,
        cooldown_bars=3, leverage_map={oil_label: lev},
        max_positions=1, correlation_gate=False,
    )
    bt_df = oil_df.copy()
    bt_df["funding"] = 0.0
    trades, stats = run_backtest({oil_label: bt_df}, cfg)
    n_tp = sum(1 for t in trades if t.exit_reason == "TP")
    n_sl = sum(1 for t in trades if t.exit_reason == "SL")
    print(f"  bars={len(oil_df)}  trades={len(trades)}  ret={stats.get('total_return_pct',0):+.2f}%  PF={stats.get('profit_factor',0):.2f}  "
          f"WR={stats.get('win_rate',0):.1f}%  DD={stats.get('max_drawdown_pct',0):.1f}%  TP={n_tp}  SL={n_sl}  final=${stats.get('final_equity',200):.2f}")

    print("\n" + "=" * 90)


if __name__ == "__main__":
    main()
