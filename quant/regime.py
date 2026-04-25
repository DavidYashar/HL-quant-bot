"""Market regime detector using 1h candle data.

Classifies the market into one of three regimes:
  TRENDING_UP   — strong uptrend (favour long pullback entries)
  TRENDING_DOWN — strong downtrend (favour short rally entries)
  RANGING       — no clear trend (favour mean-reversion)

Uses ADX for trend strength and EMA slope for direction.
"""

from __future__ import annotations

from enum import Enum

import pandas as pd

from quant.factors import adx, ema_slope


class Regime(Enum):
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    RANGING = "ranging"


def detect_regime(
    df_1h: pd.DataFrame,
    adx_period: int = 14,
    adx_trending: float = 25.0,
    adx_ranging: float = 20.0,
    ema_period: int = 21,
    slope_bars: int = 5,
) -> Regime:
    """Classify current market regime from 1h OHLCV data.

    Rules:
      ADX > adx_trending AND ema_slope > 0  → TRENDING_UP
      ADX > adx_trending AND ema_slope < 0  → TRENDING_DOWN
      ADX < adx_ranging                     → RANGING
      Otherwise (ADX between 20–25)         → RANGING (conservative)

    Returns the regime for the latest bar.
    """
    if df_1h is None or len(df_1h) < max(adx_period * 2, ema_period + slope_bars + 5):
        return Regime.RANGING  # not enough data, default safe

    adx_df = adx(df_1h, period=adx_period)
    slope = ema_slope(df_1h["close"].astype(float), period=ema_period, slope_bars=slope_bars)

    latest_adx = float(adx_df["adx"].iloc[-1])
    latest_slope = float(slope.iloc[-1])

    if pd.isna(latest_adx) or pd.isna(latest_slope):
        return Regime.RANGING

    if latest_adx >= adx_trending:
        if latest_slope > 0:
            return Regime.TRENDING_UP
        else:
            return Regime.TRENDING_DOWN

    return Regime.RANGING


def regime_series(
    df_1h: pd.DataFrame,
    adx_period: int = 14,
    adx_trending: float = 25.0,
    adx_ranging: float = 20.0,
    ema_period: int = 21,
    slope_bars: int = 5,
) -> pd.Series:
    """Compute regime for every bar (for backtesting).

    Returns a pd.Series of Regime enums, same index as df_1h.
    """
    close = df_1h["close"].astype(float)
    adx_df = adx(df_1h, period=adx_period)
    slope = ema_slope(close, period=ema_period, slope_bars=slope_bars)

    regimes = []
    for i in range(len(df_1h)):
        a = adx_df["adx"].iloc[i]
        s = slope.iloc[i]
        if pd.isna(a) or pd.isna(s):
            regimes.append(Regime.RANGING)
        elif a >= adx_trending and s > 0:
            regimes.append(Regime.TRENDING_UP)
        elif a >= adx_trending and s <= 0:
            regimes.append(Regime.TRENDING_DOWN)
        else:
            regimes.append(Regime.RANGING)

    return pd.Series(regimes, index=df_1h.index)
