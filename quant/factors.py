"""Quant factor library — pure indicator math on OHLCV DataFrames.

Every function takes a pandas DataFrame with columns:
    timestamp, open, high, low, close, volume
and returns a pd.Series (same length, NaN-padded at the start).

All RSI variants use Wilder's smoothing (matches TradingView).
"""

from __future__ import annotations

import numpy as np
import pandas as pd


# ────────────────────────────────────────────────────────────
# 1. RSI Z-Score  (mean-reversion)
#    How extreme RSI is relative to its own recent history.
#    Positive = overbought vs recent, negative = oversold vs recent.
# ────────────────────────────────────────────────────────────

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI (industry standard, matches TradingView)."""
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def rsi_zscore(close: pd.Series, rsi_period: int = 14, lookback: int = 50) -> pd.Series:
    """Z-score of RSI vs its own rolling mean/std.

    Returns: >0 = overbought vs recent, <0 = oversold vs recent.
    Typical signal: |z| > 1.5 is noteworthy, |z| > 2.0 is extreme.
    """
    rsi_vals = rsi(close, rsi_period)
    mu = rsi_vals.rolling(window=lookback, min_periods=lookback).mean()
    sigma = rsi_vals.rolling(window=lookback, min_periods=lookback).std(ddof=0)
    return (rsi_vals - mu) / sigma.replace(0, np.nan)


# ────────────────────────────────────────────────────────────
# 2. Bollinger %B  (mean-reversion)
#    Where price sits within Bollinger Bands (0–1 normal).
#    <0 = below lower band, >1 = above upper band.
# ────────────────────────────────────────────────────────────

def bollinger_pctb(close: pd.Series, period: int = 20, num_std: float = 2.0) -> pd.Series:
    """Bollinger %B — 0.0 = lower band, 0.5 = middle, 1.0 = upper band."""
    mid = close.rolling(window=period, min_periods=period).mean()
    std = close.rolling(window=period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    band_width = upper - lower
    return (close - lower) / band_width.replace(0, np.nan)


# ────────────────────────────────────────────────────────────
# 3. EMA Slope  (trend)
#    Normalised slope of EMA over N bars.
#    Positive = uptrend, negative = downtrend.
# ────────────────────────────────────────────────────────────

def ema(close: pd.Series, period: int) -> pd.Series:
    """Standard EMA."""
    return close.ewm(span=period, min_periods=period, adjust=False).mean()


def ema_slope(close: pd.Series, period: int = 21, slope_bars: int = 5) -> pd.Series:
    """Normalised EMA slope: (EMA[0] - EMA[-N]) / EMA[-N] * 100.

    Returns percentage change of EMA over `slope_bars` bars.
    +0.1 = EMA rose 0.1% over last 5 bars.
    """
    e = ema(close, period)
    prev = e.shift(slope_bars)
    return ((e - prev) / prev.replace(0, np.nan)) * 100.0


# ────────────────────────────────────────────────────────────
# 4. ADX + DI  (regime detection)
#    ADX measures trend strength (regardless of direction).
#    +DI / -DI show direction.
# ────────────────────────────────────────────────────────────

def adx(df: pd.DataFrame, period: int = 14) -> pd.DataFrame:
    """ADX, +DI, -DI using Wilder's smoothing.

    Returns DataFrame with columns: 'adx', 'plus_di', 'minus_di'.
    """
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)

    # True Range
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)

    # Directional movement
    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)

    # Wilder's smoothing (EMA with alpha=1/period)
    alpha = 1.0 / period
    atr = tr.ewm(alpha=alpha, min_periods=period, adjust=False).mean()
    smooth_plus = plus_dm.ewm(alpha=alpha, min_periods=period, adjust=False).mean()
    smooth_minus = minus_dm.ewm(alpha=alpha, min_periods=period, adjust=False).mean()

    plus_di = 100.0 * smooth_plus / atr.replace(0, np.nan)
    minus_di = 100.0 * smooth_minus / atr.replace(0, np.nan)

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx_val = dx.ewm(alpha=alpha, min_periods=period, adjust=False).mean()

    return pd.DataFrame({
        "adx": adx_val,
        "plus_di": plus_di,
        "minus_di": minus_di,
    }, index=df.index)


# ────────────────────────────────────────────────────────────
# 5. ATR Ratio  (volatility / squeeze detection)
#    Current ATR vs longer-term average ATR.
#    <0.75 = low vol squeeze, >1.25 = vol expansion.
# ────────────────────────────────────────────────────────────

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range (Wilder's smoothing)."""
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def atr_ratio(df: pd.DataFrame, fast: int = 14, slow: int = 50) -> pd.Series:
    """ATR(fast) / ATR(slow) — volatility ratio.

    <0.75 → squeeze (low vol, breakout imminent)
    0.75–1.25 → normal
    >1.25 → expansion (trending / volatile)
    """
    atr_fast = atr(df, fast)
    atr_slow = atr(df, slow)
    return atr_fast / atr_slow.replace(0, np.nan)


# ────────────────────────────────────────────────────────────
# 6. Volume Spike  (confirmation)
#    Current volume vs rolling average volume.
#    >1.5 = notable spike, >2.0 = strong spike.
# ────────────────────────────────────────────────────────────

def volume_ratio(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """Current bar volume / rolling average volume."""
    vol = df["volume"].astype(float)
    avg_vol = vol.rolling(window=period, min_periods=period).mean()
    return vol / avg_vol.replace(0, np.nan)


# ────────────────────────────────────────────────────────────
# 7. Rate of Change (ROC)  (momentum)
#    Percentage price change over N bars.
#    Positive = upward momentum, negative = downward.
# ────────────────────────────────────────────────────────────

def roc(close: pd.Series, period: int = 10) -> pd.Series:
    """Rate of Change — (close - close[N]) / close[N] * 100."""
    prev = close.shift(period)
    return ((close - prev) / prev.replace(0, np.nan)) * 100.0


# ────────────────────────────────────────────────────────────
# 8. Funding Rate Z-Score  (positioning / crowding)
#    HL pays funding every 1h. Positive funding = longs pay shorts
#    (longs are crowded → mean-reversion bearish bias).
#    Z-score makes it cross-coin comparable.
# ────────────────────────────────────────────────────────────

def funding_zscore(funding: pd.Series, lookback: int = 168) -> pd.Series:
    """Z-score of funding rate vs its rolling mean/std (default 168 = 1 week of 1h)."""
    f = funding.astype(float)
    mu = f.rolling(window=lookback, min_periods=max(24, lookback // 4)).mean()
    sigma = f.rolling(window=lookback, min_periods=max(24, lookback // 4)).std(ddof=0)
    return (f - mu) / sigma.replace(0, np.nan)


# ────────────────────────────────────────────────────────────
# Convenience: compute all factors at once
# ────────────────────────────────────────────────────────────

def compute_all(df: pd.DataFrame) -> pd.DataFrame:
    """Compute all 7 factors and return as a DataFrame.

    Input: OHLCV DataFrame (timestamp, open, high, low, close, volume).
    Output: DataFrame with columns for each factor, same index as input.
    """
    close = df["close"].astype(float)

    adx_df = adx(df, period=14)

    result = pd.DataFrame({
        # Factor 1: RSI Z-Score (mean reversion)
        "rsi": rsi(close, 14),
        "rsi_zscore": rsi_zscore(close, rsi_period=14, lookback=50),

        # Factor 2: Bollinger %B (mean reversion)
        "bb_pctb": bollinger_pctb(close, period=20, num_std=2.0),

        # Factor 3: EMA Slope (trend direction)
        "ema_slope": ema_slope(close, period=21, slope_bars=5),

        # Factor 4: ADX + DI (regime / trend strength)
        "adx": adx_df["adx"],
        "plus_di": adx_df["plus_di"],
        "minus_di": adx_df["minus_di"],

        # Factor 5: ATR Ratio (volatility squeeze)
        "atr": atr(df, 14),
        "atr_ratio": atr_ratio(df, fast=14, slow=50),

        # Factor 6: Volume Ratio (confirmation)
        "vol_ratio": volume_ratio(df, period=20),

        # Factor 7: Rate of Change (momentum)
        "roc": roc(close, period=10),
    }, index=df.index)

    # Factor 8 (optional): Funding rate z-score — only if 'funding' column was joined in
    if "funding" in df.columns:
        result["funding_zscore"] = funding_zscore(df["funding"].astype(float), lookback=168)

    return result
