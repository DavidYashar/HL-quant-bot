"""Check if 'OIL' exists on the default (USDC/USDH) dex and how it compares to xyz:CL."""
from __future__ import annotations
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
import requests

from config import Config
from quant.backtest import BacktestConfig, run_backtest
import quant.backtest as bt
bt._resample_to_1h = lambda df: df.reset_index(drop=True)


def post(payload, timeout=15.0):
    r = requests.post(Config.INFO_URL, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_candles(coin: str, dex: str | None = None, limit: int = 5000) -> pd.DataFrame:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - limit * 60 * 60 * 1000
    payload = {"type": "candleSnapshot",
               "req": {"coin": coin, "interval": "1h", "startTime": start_ms, "endTime": end_ms}}
    data = post(payload, timeout=20)
    rows = []
    for c in data or []:
        rows.append({"timestamp": int(c["t"]), "open": float(c["o"]),
                     "high": float(c["h"]), "low": float(c["l"]),
                     "close": float(c["c"]), "volume": float(c["v"])})
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def list_universe(dex: str = "") -> list[dict]:
    payload = {"type": "metaAndAssetCtxs"}
    if dex:
        payload["dex"] = dex
    data = post(payload)
    if not isinstance(data, list) or len(data) != 2:
        return []
    meta, ctxs = data
    out = []
    for u, c in zip(meta.get("universe", []), ctxs):
        out.append({
            "name": u.get("name"),
            "max_lev": u.get("maxLeverage"),
            "mark": float(c.get("markPx") or 0),
            "oi": float(c.get("openInterest") or 0),
            "vol_24h": float(c.get("dayNtlVlm") or 0),
            "funding": float(c.get("funding") or 0),
        })
    return out


def fmt_ts(ms): return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms/1000))


def main():
    print("="*90)
    print("  OIL token check: default dex vs xyz:CL")
    print("="*90)

    # ---- 1. Look for any oil-named market on the default dex ----
    print("\n[1] Searching default (perp) dex universe for oil-related names...")
    default_uni = list_universe("")
    print(f"    default-dex markets: {len(default_uni)}")
    needles = ("OIL", "CL", "BRENT", "WTI", "XAU", "GOLD", "SILVER", "SPX", "SP500")
    matches = [u for u in default_uni if any(n in u["name"].upper() for n in needles)]
    print(f"    {'symbol':<12}{'lev':>6}{'mark':>14}{'oi_usd':>16}{'vol_24h':>16}{'fund/h%':>10}")
    for u in sorted(matches, key=lambda x: -x["vol_24h"]):
        print(f"    {u['name']:<12}{u['max_lev']:>6}{u['mark']:>14,.4f}"
              f"{u['oi']*u['mark']:>16,.0f}{u['vol_24h']:>16,.0f}{u['funding']*100:>10.4f}")
    if not matches:
        print("    (no obvious oil-named tokens on default perp dex)")

    # Also list xyz dex full names so we can see everything available
    print("\n[1b] Full xyz dex universe (for reference):")
    xyz = list_universe("xyz")
    print(f"    {'symbol':<14}{'lev':>6}{'vol_24h':>16}")
    for u in sorted(xyz, key=lambda x: -x["vol_24h"])[:20]:
        if u["vol_24h"] > 0:
            print(f"    {u['name']:<14}{u['max_lev']:>6}{u['vol_24h']:>16,.0f}")

    # ---- 2. Try fetching candles for plausible default-dex oil names ----
    print("\n[2] Probing candle endpoint for plausible default-dex oil tickers:")
    oil_df = None
    oil_name = None
    for name in ["OIL", "WTI", "BRENT", "CL"]:
        df = fetch_candles(name)
        ok = "yes" if not df.empty else "no"
        print(f"    coin='{name}' on default dex -> bars={len(df)}  ({ok})")
        if not df.empty and oil_df is None:
            oil_df = df
            oil_name = name

    if oil_df is None:
        print("\n  Conclusion: no oil token on the default perp dex. xyz:CL is the only option,")
        print("  which means a USDC-to-xyz sub-account transfer is unavoidable.")
        return

    # ---- 3. Compare to xyz:CL on overlap ----
    print(f"\n[3] Comparing default-dex '{oil_name}' to xyz:CL...")
    cl_df = fetch_candles("xyz:CL")
    print(f"    {oil_name:<10}: {len(oil_df):>5} bars  {fmt_ts(int(oil_df['timestamp'].iloc[0]))} -> {fmt_ts(int(oil_df['timestamp'].iloc[-1]))}")
    print(f"    xyz:CL    : {len(cl_df):>5} bars  {fmt_ts(int(cl_df['timestamp'].iloc[0]))} -> {fmt_ts(int(cl_df['timestamp'].iloc[-1]))}")

    merged = pd.merge(
        oil_df[["timestamp", "close"]].rename(columns={"close": "oil"}),
        cl_df[["timestamp", "close"]].rename(columns={"close": "cl"}),
        on="timestamp", how="inner",
    )
    if merged.empty:
        print("    no timestamp overlap, abort comparison.")
        return
    n = len(merged)
    merged["oil_r"] = np.log(merged["oil"]).diff()
    merged["cl_r"] = np.log(merged["cl"]).diff()
    rho_price = merged["oil"].corr(merged["cl"])
    rho_ret = merged["oil_r"].corr(merged["cl_r"])
    px_ratio = (merged["oil"] / merged["cl"])
    print(f"    overlap bars: {n} (~{n/24:.1f}d)")
    print(f"    price level corr        : {rho_price:+.4f}")
    print(f"    1H log-return corr      : {rho_ret:+.4f}   <-- this is the one that matters")
    print(f"    price ratio oil/cl      : mean={px_ratio.mean():.4f}  std={px_ratio.std():.4f}  "
          f"min={px_ratio.min():.4f}  max={px_ratio.max():.4f}")

    # ---- 4. Correlation of OIL vs BTC/ETH (the diversifier check) ----
    print(f"\n[4] '{oil_name}' vs BTC / ETH (diversifier check):")
    btc = fetch_candles("BTC")
    eth = fetch_candles("ETH")
    df = pd.DataFrame({"timestamp": btc["timestamp"],
                       "btc": np.log(btc["close"]).diff(),
                       "eth": np.log(eth["close"]).diff()})
    df = df.merge(pd.DataFrame({"timestamp": oil_df["timestamp"],
                                "oil": np.log(oil_df["close"]).diff()}),
                  on="timestamp", how="inner").dropna()
    print(f"    aligned bars: {len(df)} (~{len(df)/24:.0f}d)")
    print(f"    {oil_name} vs BTC  Pearson rho = {df['oil'].corr(df['btc']):+.3f}")
    print(f"    {oil_name} vs ETH  Pearson rho = {df['oil'].corr(df['eth']):+.3f}")

    # ---- 5. Strategy edge on the default-dex OIL token ----
    print(f"\n[5] Strategy edge on '{oil_name}' (live params):")
    # find max lev from default universe
    lev = 20
    for u in default_uni:
        if u["name"] == oil_name:
            lev = min(int(u["max_lev"] or 20), 20)
            break
    cfg = BacktestConfig(
        coins=[oil_name], start_equity=200.0,
        entry_threshold=50, tp_atr_mult=4.0, sl_atr_mult=1.75, risk_pct=0.5,
        cooldown_bars=3, leverage_map={oil_name: lev},
        max_positions=1, correlation_gate=False,
    )
    bt_df = oil_df.copy()
    bt_df["funding"] = 0.0
    trades, stats = run_backtest({oil_name: bt_df}, cfg)
    n_tp = sum(1 for t in trades if t.exit_reason == "TP")
    n_sl = sum(1 for t in trades if t.exit_reason == "SL")
    print(f"    bars={len(oil_df)}  trades={len(trades)}  "
          f"ret={stats.get('total_return_pct',0):+.2f}%  PF={stats.get('profit_factor',0):.2f}  "
          f"WR={stats.get('win_rate',0):.1f}%  DD={stats.get('max_drawdown_pct',0):.1f}%  "
          f"TP_hits={n_tp}  SL_hits={n_sl}  final=${stats.get('final_equity',200):.2f}")

    print("\n" + "="*90)
    print("  Decision:")
    print(f"  - If '{oil_name}' return-correlation with xyz:CL > 0.95 -> same underlying, USE IT (no transfer)")
    print(f"  - Else, the default-dex name tracks something different and you still need xyz:CL")
    print("="*90)


if __name__ == "__main__":
    main()
