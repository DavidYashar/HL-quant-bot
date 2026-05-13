"""Build the ML feature matrix from the Postgres warehouse.

Reads `candles_1h` + `funding_1h` + `oi_snapshot` for each coin, computes the
same indicator features the live rule scorer uses, plus OI deltas and
calendar/session features that the rule scorer cannot exploit.

Output: `ml/data/features.parquet` with columns:
    coin, ts, close,
    rsi_14, rsi_z_50, bb_pctb_20,
    ema_slope_21_5, adx_14, plus_di_14, minus_di_14,
    atr_14, atr_ratio_14_50, vol_ratio_20, roc_10,
    funding, funding_z_168,
    oi, oi_chg_24h_pct, oi_z_168,
    hour_sin, hour_cos, dow_sin, dow_cos,
    is_active

Usage:
    python -m ml.build_features                       # all coins from .env COINS + xyz:SP500
    python -m ml.build_features BTC ETH HYPE          # explicit coin list
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from config import Config
from quant import factors as F
from warehouse import db, reader

OUT_DIR = Path(__file__).resolve().parent / "data"
OUT_PATH = OUT_DIR / "features.parquet"

# Coins we want to train on. xyz:SP500 must be added because Config.COINS
# may exclude it (it's a data-only stage right now).
DEFAULT_COINS = list(Config.COINS) + ["xyz:SP500"]


def _resample_oi_hourly(df_oi: pd.DataFrame) -> pd.DataFrame:
    """Per-minute OI snapshots → hourly median, indexed by hour-aligned ts (ms)."""
    if df_oi.empty:
        return pd.DataFrame(columns=["timestamp", "oi"])
    s = df_oi.copy()
    s["timestamp"] = pd.to_datetime(s["timestamp"], unit="ms", utc=True)
    s = s.set_index("timestamp")
    hourly = s["oi"].resample("1h").median().dropna().to_frame()
    hourly = hourly.reset_index()
    hourly["timestamp"] = (hourly["timestamp"].astype("int64") // 1_000_000).astype("int64")
    return hourly


def _zscore(s: pd.Series, lookback: int) -> pd.Series:
    mu = s.rolling(window=lookback, min_periods=max(24, lookback // 4)).mean()
    sigma = s.rolling(window=lookback, min_periods=max(24, lookback // 4)).std(ddof=0)
    return (s - mu) / sigma.replace(0, np.nan)


def build_for_coin(conn, coin: str) -> pd.DataFrame:
    candles = reader.load_candles(conn, "candles_1h", coin)
    if candles.empty or len(candles) < 100:
        print(f"  [{coin}] skipped — only {len(candles)} candle rows")
        return pd.DataFrame()

    funding = reader.load_funding(conn, coin)
    oi = reader.load_oi_history(conn, coin)

    df = candles.copy()
    df = df.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
    close = df["close"].astype(float)

    # ── live-equivalent indicator features ────────────────────────────
    df["rsi_14"] = F.rsi(close, 14)
    df["rsi_z_50"] = F.rsi_zscore(close, 14, 50)
    df["bb_pctb_20"] = F.bollinger_pctb(close, 20, 2.0)
    df["ema_slope_21_5"] = F.ema_slope(close, 21, 5)
    adx_df = F.adx(df, 14)
    df["adx_14"] = adx_df["adx"]
    df["plus_di_14"] = adx_df["plus_di"]
    df["minus_di_14"] = adx_df["minus_di"]
    df["atr_14"] = F.atr(df, 14)
    df["atr_ratio_14_50"] = F.atr_ratio(df, 14, 50)
    df["vol_ratio_20"] = F.volume_ratio(df, 20)
    df["roc_10"] = F.roc(close, 10)

    # ── funding ──────────────────────────────────────────────────────
    if not funding.empty:
        f = funding[["timestamp", "funding_rate"]].rename(columns={"funding_rate": "funding"})
        df = df.merge(f, on="timestamp", how="left")
        df["funding"] = df["funding"].astype(float).ffill()
        df["funding_z_168"] = F.funding_zscore(df["funding"], 168)
    else:
        df["funding"] = np.nan
        df["funding_z_168"] = np.nan

    # ── OI: resample per-minute snapshots → hourly median, then features ─
    oi_h = _resample_oi_hourly(oi)
    if not oi_h.empty:
        df = df.merge(oi_h, on="timestamp", how="left")
        df["oi"] = df["oi"].astype(float).ffill()
        df["oi_chg_24h_pct"] = (df["oi"] / df["oi"].shift(24) - 1.0) * 100.0
        df["oi_z_168"] = _zscore(df["oi"], 168)
    else:
        df["oi"] = np.nan
        df["oi_chg_24h_pct"] = np.nan
        df["oi_z_168"] = np.nan

    # ── calendar / session ──────────────────────────────────────────
    ts_dt = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    hour = ts_dt.dt.hour
    dow = ts_dt.dt.dayofweek
    df["hour_sin"] = np.sin(2 * np.pi * hour / 24.0)
    df["hour_cos"] = np.cos(2 * np.pi * hour / 24.0)
    df["dow_sin"] = np.sin(2 * np.pi * dow / 7.0)
    df["dow_cos"] = np.cos(2 * np.pi * dow / 7.0)

    # ── active-bar flag (matters for xyz:SP500 session gaps) ───────
    # A bar is "active" if the past 4 bars include any volume.
    df["is_active"] = (df["volume"].rolling(4, min_periods=1).sum() > 0).astype(int)

    df.insert(0, "coin", coin)
    df = df[[
        "coin", "timestamp", "close",
        "rsi_14", "rsi_z_50", "bb_pctb_20",
        "ema_slope_21_5", "adx_14", "plus_di_14", "minus_di_14",
        "atr_14", "atr_ratio_14_50", "vol_ratio_20", "roc_10",
        "funding", "funding_z_168",
        "oi", "oi_chg_24h_pct", "oi_z_168",
        "hour_sin", "hour_cos", "dow_sin", "dow_cos",
        "is_active",
    ]].rename(columns={"timestamp": "ts"})
    return df


def main(coins: list[str]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    parts: list[pd.DataFrame] = []
    with db.connect() as conn:
        for coin in coins:
            print(f"[features] {coin} ...", flush=True)
            df = build_for_coin(conn, coin)
            if df.empty:
                continue
            print(f"  -> {len(df)} rows  span={pd.to_datetime(df['ts'].iloc[0], unit='ms', utc=True)} → {pd.to_datetime(df['ts'].iloc[-1], unit='ms', utc=True)}")
            parts.append(df)

    if not parts:
        print("no data — nothing written")
        return

    full = pd.concat(parts, ignore_index=True)
    # Drop rows where the longest-lookback feature is still warming up
    full = full.dropna(subset=["rsi_z_50", "atr_ratio_14_50", "ema_slope_21_5"]).reset_index(drop=True)

    full.to_parquet(OUT_PATH, index=False)
    print(f"\nwrote {len(full)} rows → {OUT_PATH}")
    print(full.groupby("coin")["ts"].agg(["count", "min", "max"]).assign(
        first=lambda x: pd.to_datetime(x["min"], unit="ms", utc=True),
        last=lambda x: pd.to_datetime(x["max"], unit="ms", utc=True),
    )[["count", "first", "last"]])


if __name__ == "__main__":
    args = sys.argv[1:] or DEFAULT_COINS
    main(args)
