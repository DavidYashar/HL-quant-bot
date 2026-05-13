"""ML scorer — drop-in replacement for the hand-tuned rule scorer.

Loads an XGBoost model trained by `python -m ml.train_xgb` and produces a
score in `[-100, +100]` for the latest bar of an OHLCV+funding+OI snapshot.

Activation: set `USE_ML_SCORER=true` in `.env`. The engine should fall back
to the rule scorer if the model file is missing or this module fails to load.

Model selection: env var `ML_MODEL_NAME` (default `xgb_scorer`). The shadow
logger uses `xgb_scorer_cls_60d_btc` (the walk-forward winner). The model
metadata json (`<name>.meta.json`) stores `mode` (`reg` | `cls`),
`feature_cols`, and `calibration_p95_abs_pred`. Both regressor and binary
classifier targets are supported. Cross-coin features (e.g. `btc_roc_10`)
are passed via the `extra_features` dict argument to `compute_score_ml`.

Public API (mirrors `quant.scorer.compute_score`):

    score, side, regime, factor_values = compute_score_ml(
        df, funding=None, oi=None, extra_features=None, model_name=None
    )

`df` must have columns: timestamp, open, high, low, close, volume.
`funding`/`oi` are optional pandas Series indexed identically to df.
`extra_features` is an optional dict[str, float] of last-bar values for
cross-coin features the model expects (e.g. {"btc_roc_10": 0.012,
"btc_atr_ratio_14_50": 1.05}).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from quant import factors as F
from quant.regime import Regime, detect_regime  # for legacy compatibility w/ engine

_MODEL = None
_META = None
_MODE: str = "reg"
_LOADED_NAME: str | None = None


def _model_name() -> str:
    return os.getenv("ML_MODEL_NAME", "xgb_scorer").strip() or "xgb_scorer"


def _model_paths(name: str | None = None):
    n = name or _model_name()
    base = Path(__file__).resolve().parent.parent / "ml" / "models"
    return base / f"{n}.json", base / f"{n}.meta.json"


def is_available(name: str | None = None) -> bool:
    mp, mtp = _model_paths(name)
    return mp.exists() and mtp.exists()


def _load(name: str | None = None) -> None:
    global _MODEL, _META, _MODE, _LOADED_NAME
    n = name or _model_name()
    if _MODEL is not None and _LOADED_NAME == n:
        return
    mp, mtp = _model_paths(n)
    if not mp.exists():
        raise FileNotFoundError(
            f"ML scorer model not found at {mp}; "
            f"train with `python -m ml.train_xgb [--tag _suffix]`"
        )
    _META = json.loads(mtp.read_text())
    mode = str(_META.get("mode", "reg")).lower()
    try:
        from xgboost import XGBRegressor, XGBClassifier
    except ImportError as e:
        raise RuntimeError("xgboost not installed; pip install xgboost") from e
    m = XGBClassifier() if mode == "cls" else XGBRegressor()
    m.load_model(str(mp))
    _MODEL = m
    _MODE = mode
    _LOADED_NAME = n


def get_meta(name: str | None = None) -> dict:
    """Return loaded model metadata (loads model if needed)."""
    _load(name)
    assert _META is not None
    return _META


def _compute_features(df: pd.DataFrame, funding: Optional[pd.Series] = None,
                      oi: Optional[pd.Series] = None) -> pd.DataFrame:
    """Compute the same per-coin feature columns as ml.build_features for the entire df.

    Cross-coin features (e.g. btc_roc_10) are NOT computed here — they must be
    supplied via the `extra_features` dict to `compute_score_ml`.
    """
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
                     oi: Optional[pd.Series] = None,
                     extra_features: Optional[dict] = None,
                     model_name: Optional[str] = None
                     ) -> tuple[float, Optional[str], Regime, dict]:
    """Return (score, side, regime, factor_values) for the LATEST bar of df.

    `score` ∈ [-100, +100].  `side` ∈ {"LONG", "SHORT", None}.

    For classifier models, the prediction is the probability of UP, mapped to
    `(p - 0.5) * 200` then calibrated with the train-time p95 of |pred|.
    """
    _load(model_name)
    assert _META is not None and _MODEL is not None
    feat_cols = list(_META["feature_cols"])
    p95 = float(_META.get("calibration_p95_abs_pred") or 1e-9) or 1e-9

    feats = _compute_features(df, funding=funding, oi=oi)

    # Inject cross-coin / extra features as constant columns (last-bar value)
    if extra_features:
        for k, v in extra_features.items():
            feats[k] = float(v) if v is not None and np.isfinite(v) else np.nan

    # Make sure every expected feature column exists (NaN fallback — XGB handles)
    for c in feat_cols:
        if c not in feats.columns:
            feats[c] = np.nan

    last_row = feats[feat_cols].iloc[[-1]]

    # Critical per-coin indicators must be present; cross-coin extras may be NaN
    critical = [c for c in ("rsi_z_50", "ema_slope_21_5", "atr_ratio_14_50") if c in feat_cols]
    if any(pd.isna(last_row[c].iloc[0]) for c in critical):
        regime = detect_regime(df) if len(df) >= 50 else Regime.RANGING
        return 0.0, None, regime, {
            c: (float(last_row[c].iloc[0]) if pd.notna(last_row[c].iloc[0]) else float("nan"))
            for c in feat_cols
        }

    if _MODE == "cls":
        proba_up = float(_MODEL.predict_proba(last_row.values)[0, 1])
        pred = (proba_up - 0.5) * 200.0
    else:
        pred = float(_MODEL.predict(last_row.values)[0])

    score = float(np.clip(pred / p95 * 100.0, -100.0, 100.0))
    side = "LONG" if score >= 50.0 else ("SHORT" if score <= -50.0 else None)
    regime = detect_regime(df) if len(df) >= 50 else Regime.RANGING

    factor_values = {
        c: (float(last_row[c].iloc[0]) if pd.notna(last_row[c].iloc[0]) else float("nan"))
        for c in feat_cols
    }
    factor_values["ml_pred_raw"] = pred
    factor_values["ml_calibration_p95"] = p95
    factor_values["ml_mode"] = _MODE
    return score, side, regime, factor_values
