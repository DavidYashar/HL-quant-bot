"""ML scorer — drop-in replacement for the hand-tuned rule scorer.

Loads the XGBoost model trained by `python -m ml.train_xgb` and produces a
score in `[-100, +100]` for the latest bar of an OHLCV+funding+OI snapshot.

Activation: set `USE_ML_SCORER=true` in `.env`. The engine should fall back
to the rule scorer if the model file is missing or this module fails to load.

Public API (mirrors `quant.scorer.compute_score`):

    score, side, regime, factor_values = compute_score_ml(df, funding=None, oi=None)

`df` must have columns: timestamp, open, high, low, close, volume.
`funding` and `oi` are optional pandas Series indexed identically to df
(by `timestamp` ms). Missing values are filled with NaN and the model
handles them via xgboost's native NaN handling.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from quant import factors as F
from quant.regime import Regime, detect_regime  # for legacy compatibility w/ engine

_MODEL = None
_META = None


def _model_paths():
    base = Path(__file__).resolve().parent.parent / "ml" / "models"
    return base / "xgb_scorer.json", base / "xgb_scorer.meta.json"


def is_available() -> bool:
    mp, mtp = _model_paths()
    return mp.exists() and mtp.exists()


def _load():
    global _MODEL, _META
    if _MODEL is not None:
        return
    try:
        from xgboost import XGBRegressor
    except ImportError as e:
        raise RuntimeError("xgboost not installed; pip install xgboost") from e
    mp, mtp = _model_paths()
    if not mp.exists():
        raise FileNotFoundError(f"ML scorer model not found at {mp}; train with `python -m ml.train_xgb`")
    _META = json.loads(mtp.read_text())
    m = XGBRegressor()
    m.load_model(str(mp))
    _MODEL = m


def _compute_features(df: pd.DataFrame, funding: Optional[pd.Series] = None,
                      oi: Optional[pd.Series] = None) -> pd.DataFrame:
    """Compute the same feature columns as ml.build_features for the entire df."""
    out = pd.DataFrame(index=df.index)
    close = df["close"].astype(float)

    out["rsi_14"] = F.rsi(close, 14)
    out["rsi_z_50"] = F.rsi_zscore(close, 14, 50)
    out["bb_pctb_20"] = F.bollinger_pctb(close, 20, 2.0)
    out["ema_slope_21_5"] = F.ema_slope(close, 21, 5)
    adx_df = F.adx(df, 14)
    out["adx_14"] = adx_df["adx"]
    out["plus_di_14"] = adx_df["plus_di"]
    out["minus_di_14"] = adx_df["minus_di"]
    out["atr_14"] = F.atr(df, 14)
    out["atr_ratio_14_50"] = F.atr_ratio(df, 14, 50)
    out["vol_ratio_20"] = F.volume_ratio(df, 20)
    out["roc_10"] = F.roc(close, 10)

    if funding is not None and len(funding) == len(df):
        out["funding"] = pd.Series(funding).astype(float).reset_index(drop=True)
        out["funding_z_168"] = F.funding_zscore(out["funding"], 168)
    else:
        out["funding"] = np.nan
        out["funding_z_168"] = np.nan

    if oi is not None and len(oi) == len(df):
        oi_s = pd.Series(oi).astype(float).reset_index(drop=True)
        out["oi_chg_24h_pct"] = (oi_s / oi_s.shift(24) - 1.0) * 100.0
        mu = oi_s.rolling(168, min_periods=42).mean()
        sd = oi_s.rolling(168, min_periods=42).std(ddof=0)
        out["oi_z_168"] = (oi_s - mu) / sd.replace(0, np.nan)
    else:
        out["oi_chg_24h_pct"] = np.nan
        out["oi_z_168"] = np.nan

    ts_dt = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    hour = ts_dt.dt.hour
    dow = ts_dt.dt.dayofweek
    out["hour_sin"] = np.sin(2 * np.pi * hour / 24.0).values
    out["hour_cos"] = np.cos(2 * np.pi * hour / 24.0).values
    out["dow_sin"] = np.sin(2 * np.pi * dow / 7.0).values
    out["dow_cos"] = np.cos(2 * np.pi * dow / 7.0).values
    out["is_active"] = (df["volume"].rolling(4, min_periods=1).sum() > 0).astype(int).values

    return out


def compute_score_ml(df: pd.DataFrame,
                     funding: Optional[pd.Series] = None,
                     oi: Optional[pd.Series] = None) -> tuple[float, str, Regime, dict]:
    """Return (score, side, regime, factor_values) for the LATEST bar of df.

    `score` ∈ [-100, +100].  `side` ∈ {"LONG", "SHORT", None}.

    Regime is computed by the existing detector (kept so engine status logs
    and gates remain unchanged); the ML scorer ignores it directly.
    """
    _load()
    feat_cols = _META["feature_cols"]
    p95 = float(_META["calibration_p95_abs_pred"]) or 1e-9

    feats = _compute_features(df, funding=funding, oi=oi)
    last_row = feats[feat_cols].iloc[[-1]]
    if last_row.isna().any(axis=1).iloc[0]:
        # Not enough warm-up — return neutral
        regime = detect_regime(df) if len(df) >= 50 else Regime.RANGING
        return 0.0, None, regime, {c: float(last_row[c].iloc[0]) for c in feat_cols}

    pred = float(_MODEL.predict(last_row.values)[0])
    score = float(np.clip(pred / p95 * 100.0, -100.0, 100.0))

    # Side selection mirrors the rule scorer: |score| >= 50 → trade
    side = "LONG" if score >= 50.0 else ("SHORT" if score <= -50.0 else None)
    regime = detect_regime(df) if len(df) >= 50 else Regime.RANGING
    factor_values = {c: float(last_row[c].iloc[0]) for c in feat_cols}
    factor_values["ml_pred_raw"] = pred
    factor_values["ml_calibration_p95"] = p95
    return score, side, regime, factor_values
