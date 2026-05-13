"""Shadow logger: records hourly rule-scorer + ML-scorer predictions to JSONL.

Designed to run via cron once per hour (e.g. `5 * * * *`). Reads candles,
funding and OI from the Postgres warehouse for every coin in `Config.COINS`
(plus `xyz:SP500`), computes the latest-bar rule score and ML score, and
appends one JSON line per coin to `live_logs/ml_shadow.jsonl`.

Zero coupling to the live trading bot. Safe to run alongside the bot.

Usage:
    python -m ml.shadow_logger                      # uses default model
    ML_MODEL_NAME=xgb_scorer_cls_60d_btc python -m ml.shadow_logger
    python -m ml.shadow_logger --coins BTC ETH      # explicit subset
    python -m ml.shadow_logger --dry-run            # print, don't write

Each JSONL record has:
  ts_run            : when this script ran (epoch ms, UTC)
  candle_ts         : timestamp of the latest closed candle used (epoch ms)
  coin              : symbol
  close             : last close price
  regime            : detected regime string
  rule_score        : numeric score in [-100, +100]
  rule_side         : "long" / "short" / null
  rule_th_default   : 50 (constant — what the bot would use without overrides)
  rule_th_override  : per-coin override value if any, else 50
  rule_would_trade_default     : bool
  rule_would_trade_overridden  : bool
  ml_score          : numeric score in [-100, +100]
  ml_side           : "LONG" / "SHORT" / null
  ml_pred_raw       : raw model output (regression value or signed proba shift)
  ml_would_trade_50 : bool (|ml_score| >= 50)
  ml_would_trade_75 : bool (|ml_score| >= 75) — high-confidence gate
  ml_model_name     : which model was loaded
  ml_mode           : "reg" or "cls"
  agree_50          : rule_side == ml_side at |score|>=50, both non-null
  agree_75          : rule_side == ml_side at |ml_score|>=75 (and rule fired)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from config import Config
from quant import factors as F
from quant.regime import detect_regime
from quant.scorer import score_bar
from quant.scorer_ml import compute_score_ml, get_meta, is_available
from warehouse import db, reader

LOG_PATH = Path(__file__).resolve().parent.parent / "live_logs" / "ml_shadow.jsonl"
WARMUP_BARS = 250  # plenty for funding_z_168 + atr_ratio_14_50 + rsi_z_50


def _resample_oi_hourly(df_oi: pd.DataFrame) -> pd.DataFrame:
    if df_oi.empty:
        return pd.DataFrame(columns=["timestamp", "oi"])
    s = df_oi.copy()
    s["timestamp"] = pd.to_datetime(s["timestamp"], unit="ms", utc=True)
    s = s.set_index("timestamp")
    hourly = s["oi"].resample("1h").median().dropna().to_frame()
    hourly = hourly.reset_index()
    hourly["timestamp"] = (hourly["timestamp"].astype("int64") // 1_000_000).astype("int64")
    return hourly


def _load_coin_frame(conn, coin: str, n_bars: int = WARMUP_BARS) -> Optional[pd.DataFrame]:
    """Load last `n_bars` of merged candles+funding+OI for one coin.

    Returns None if not enough warm-up candles available.
    """
    candles = reader.load_candles(conn, "candles_1h", coin)
    if candles.empty or len(candles) < 100:
        return None
    candles = candles.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
    candles = candles.tail(n_bars).reset_index(drop=True)

    funding = reader.load_funding(conn, coin)
    if not funding.empty:
        f = funding[["timestamp", "funding_rate"]].rename(columns={"funding_rate": "funding"})
        candles = candles.merge(f, on="timestamp", how="left")
        candles["funding"] = candles["funding"].astype(float).ffill()
    else:
        candles["funding"] = np.nan

    oi_h = _resample_oi_hourly(reader.load_oi_history(conn, coin))
    if not oi_h.empty:
        candles = candles.merge(oi_h, on="timestamp", how="left")
        candles["oi"] = candles["oi"].astype(float).ffill()
    else:
        candles["oi"] = np.nan

    return candles


def _btc_extra_features(df_btc: pd.DataFrame) -> dict:
    """Compute the cross-coin BTC features expected by some ML models."""
    if df_btc is None or df_btc.empty or len(df_btc) < 60:
        return {"btc_roc_10": float("nan"), "btc_atr_ratio_14_50": float("nan")}
    close = df_btc["close"].astype(float)
    btc_roc = float(F.roc(close, 10).iloc[-1])
    btc_atr_ratio = float(F.atr_ratio(df_btc, 14, 50).iloc[-1])
    return {"btc_roc_10": btc_roc, "btc_atr_ratio_14_50": btc_atr_ratio}


def _rule_score(df: pd.DataFrame) -> tuple[float, Optional[str], str, dict]:
    """Run the hand-tuned rule scorer on the latest bar of df.

    Returns (score, side, regime_str, components).
    """
    from quant.factors import compute_all  # imported here to avoid touching import order
    factors = compute_all(df)
    row = factors.iloc[-1]

    if pd.isna(row.get("rsi_zscore")) or pd.isna(row.get("adx")):
        return 0.0, None, "unknown", {}

    regime = detect_regime(df)
    funding_z = None
    if "funding" in df.columns and df["funding"].notna().any():
        try:
            funding_z = float(F.funding_zscore(df["funding"].astype(float), 168).iloc[-1])
            if not np.isfinite(funding_z):
                funding_z = None
        except Exception:
            funding_z = None

    res = score_bar(
        rsi_z=float(row["rsi_zscore"]),
        bb_pctb=float(row.get("bb_pctb", 0.5)),
        ema_slope_val=float(row.get("ema_slope", 0.0)),
        adx_val=float(row.get("adx", 0.0)),
        plus_di=float(row.get("plus_di", 0.0)),
        minus_di=float(row.get("minus_di", 0.0)),
        atr_ratio_val=float(row.get("atr_ratio", 1.0)),
        vol_ratio_val=float(row.get("vol_ratio", 1.0)),
        roc_val=float(row.get("roc", 0.0)),
        regime=regime,
        entry_threshold=50.0,  # only used for side gate; we override below
        funding_z=funding_z,
    )
    return float(res.score), res.side, regime.value, dict(res.components or {})


def _override_th(coin: str) -> float:
    ov = (Config.COIN_STRATEGY_OVERRIDES or {}).get(coin, {}) or {}
    return float(ov.get("th", 50.0))


def process_coin(conn, coin: str, btc_extras: dict, ml_model_name: Optional[str]) -> Optional[dict]:
    df = _load_coin_frame(conn, coin)
    if df is None or len(df) < 60:
        return None

    last_close = float(df["close"].iloc[-1])
    candle_ts = int(df["timestamp"].iloc[-1])

    rule_score, rule_side, regime_str, _ = _rule_score(df)
    th_override = _override_th(coin)
    th_default = 50.0
    rule_would_default = abs(rule_score) >= th_default and rule_side is not None
    rule_would_overridden = abs(rule_score) >= th_override and rule_side is not None

    funding_series = df["funding"] if "funding" in df.columns else None
    oi_series = df["oi"] if "oi" in df.columns else None
    try:
        ml_score, ml_side, _ml_regime, ml_factors = compute_score_ml(
            df, funding=funding_series, oi=oi_series,
            extra_features=btc_extras, model_name=ml_model_name,
        )
    except Exception as e:
        print(f"  [ML ERROR] {coin}: {e}", file=sys.stderr)
        return None

    ml_pred_raw = float(ml_factors.get("ml_pred_raw", float("nan")))
    ml_mode = str(ml_factors.get("ml_mode", "reg"))
    ml_would_50 = abs(ml_score) >= 50.0
    ml_would_75 = abs(ml_score) >= 75.0

    # Direction agreement: normalise both to lowercase short tokens
    rs = (rule_side or "").lower() if rule_side else None
    ms = (ml_side or "").lower() if ml_side else None
    agree_50 = bool(rs and ms and rs == ms)
    agree_75 = bool(rs and ms_75_match(ml_score, ms, rs))

    return {
        "ts_run": int(time.time() * 1000),
        "candle_ts": candle_ts,
        "coin": coin,
        "close": last_close,
        "regime": regime_str,
        "rule_score": round(rule_score, 4),
        "rule_side": rule_side,
        "rule_th_default": th_default,
        "rule_th_override": th_override,
        "rule_would_trade_default": rule_would_default,
        "rule_would_trade_overridden": rule_would_overridden,
        "ml_score": round(ml_score, 4),
        "ml_side": ml_side,
        "ml_pred_raw": round(ml_pred_raw, 6) if np.isfinite(ml_pred_raw) else None,
        "ml_would_trade_50": ml_would_50,
        "ml_would_trade_75": ml_would_75,
        "ml_model_name": ml_model_name or os.getenv("ML_MODEL_NAME", "xgb_scorer"),
        "ml_mode": ml_mode,
        "agree_50": agree_50,
        "agree_75": agree_75,
    }


def ms_75_match(ml_score: float, ml_side_lc: Optional[str], rule_side_lc: Optional[str]) -> bool:
    if not ml_side_lc or not rule_side_lc:
        return False
    if abs(ml_score) < 75.0:
        return False
    return ml_side_lc == rule_side_lc


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coins", nargs="*", default=None,
                    help="explicit coin subset (default: Config.COINS + xyz:SP500)")
    ap.add_argument("--model", default=None,
                    help="ML model name without .json (default: $ML_MODEL_NAME or xgb_scorer)")
    ap.add_argument("--dry-run", action="store_true", help="print to stdout, don't append to JSONL")
    args = ap.parse_args()

    coins = args.coins or (list(Config.COINS) + ["xyz:SP500"])
    # de-dup while preserving order
    seen = set()
    coins = [c for c in coins if not (c in seen or seen.add(c))]

    model_name = args.model or os.getenv("ML_MODEL_NAME") or "xgb_scorer"
    if not is_available(model_name):
        raise SystemExit(
            f"ML model '{model_name}' not found at ml/models/{model_name}.json — "
            f"run `python -m ml.train_xgb [--tag _suffix]` first"
        )
    meta = get_meta(model_name)
    needs_btc = any(c.startswith("btc_") for c in meta.get("feature_cols", []))

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    print(f"[shadow] model={model_name}  mode={meta.get('mode','reg')}  "
          f"features={len(meta.get('feature_cols', []))}  "
          f"needs_btc_xfeat={needs_btc}  coins={len(coins)}")

    btc_extras: dict = {}
    if needs_btc:
        with db.connect() as conn:
            df_btc = _load_coin_frame(conn, "BTC")
        if df_btc is None:
            print("  [warn] BTC frame unavailable — cross-coin features will be NaN")
            btc_extras = {"btc_roc_10": float("nan"), "btc_atr_ratio_14_50": float("nan")}
        else:
            btc_extras = _btc_extra_features(df_btc)
            print(f"  btc_extras: {btc_extras}")

    n_logged = 0
    fh = None if args.dry_run else open(LOG_PATH, "a", encoding="utf-8")
    try:
        with db.connect() as conn:
            for coin in coins:
                rec = process_coin(conn, coin, btc_extras, model_name)
                if rec is None:
                    print(f"  [{coin}] skipped — insufficient data")
                    continue
                line = json.dumps(rec, separators=(",", ":"))
                if args.dry_run:
                    print(f"  {line}")
                else:
                    fh.write(line + "\n")
                n_logged += 1
                # one-line summary
                print(
                    f"  [{coin:<10}] regime={rec['regime']:<14} "
                    f"rule={rec['rule_score']:+6.1f}({rec['rule_side'] or '-'}) "
                    f"ml={rec['ml_score']:+6.1f}({rec['ml_side'] or '-'}) "
                    f"trade50={'Y' if rec['ml_would_trade_50'] else 'n'} "
                    f"trade75={'Y' if rec['ml_would_trade_75'] else 'n'} "
                    f"agree75={'Y' if rec['agree_75'] else 'n'}"
                )
    finally:
        if fh is not None:
            fh.close()

    print(f"[shadow] wrote {n_logged} records → {LOG_PATH}" if not args.dry_run
          else f"[shadow] dry-run: would have written {n_logged} records")


if __name__ == "__main__":
    main()
