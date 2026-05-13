"""Walk-forward XGBoost trainer with the same gating rules as the rule scorer.

Pipeline:
    1. Load ml/data/dataset.parquet (built by build_features + build_labels).
    2. Sort all rows globally by ts; slide a (train=180d, test=14d, step=14d)
       window across the whole multi-coin panel.
    3. In each window:
         - Train XGBRegressor on `target_reg` with `sample_weight`.
         - Predict on the OOS test window.
         - Convert prediction → score in [-100, +100] using train-set
           95th-percentile of |pred|.
         - Simulate a simple "trade if |score|>=50, exit at +4h close"
           strategy on OOS bars; collect per-window return.
    4. Compute IS→OOS decay; print the gate verdict.
    5. Persist the FINAL model (retrained on the full panel) to
       ml/models/xgb_scorer.json plus a metadata json.

Gate (from architecture doc § 17 Step 2):
    Deploy only if avg OOS return > +2.28%/2wk AND IS→OOS decay < 70%.

Usage:
    python -m ml.train_xgb
    python -m ml.train_xgb --train-days 180 --test-days 14
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
import pandas as pd

DATA_DIR = Path(__file__).resolve().parent / "data"
MODEL_DIR = Path(__file__).resolve().parent / "models"
DATASET = DATA_DIR / "dataset.parquet"

FEATURE_COLS = [
    "rsi_14", "rsi_z_50", "bb_pctb_20",
    "ema_slope_21_5", "adx_14", "plus_di_14", "minus_di_14",
    "atr_14", "atr_ratio_14_50", "vol_ratio_20", "roc_10",
    "funding", "funding_z_168",
    "oi_chg_24h_pct", "oi_z_168",
    "hour_sin", "hour_cos", "dow_sin", "dow_cos",
    "is_active",
]
TARGET_COL = "target_reg"
WEIGHT_COL = "sample_weight"

# Gate thresholds (from base-bot-architecture.md § 17)
GATE_OOS_AVG_PCT_PER_2WK = 2.28
GATE_DECAY_MAX = 0.70

DAY_MS = 86_400_000


@dataclass
class WindowResult:
    train_start: int
    train_end: int
    test_start: int
    test_end: int
    n_train: int
    n_test: int
    n_trades: int
    is_return_pct: float
    oos_return_pct: float
    oos_wr: float
    pred_p95: float


def _make_xgb():
    try:
        from xgboost import XGBRegressor
    except ImportError as e:
        raise SystemExit(
            "xgboost not installed. Install with:\n"
            "  pip install xgboost scikit-learn pyarrow\n"
        ) from e
    return XGBRegressor(
        n_estimators=400,
        max_depth=5,
        learning_rate=0.05,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_weight=10,
        reg_lambda=1.0,
        tree_method="hist",
        n_jobs=4,
        random_state=42,
        verbosity=0,
    )


def _simulate_window(test_df: pd.DataFrame, preds: np.ndarray, p95: float, threshold: float = 50.0) -> tuple[float, int, float]:
    """Return (cumulative pct return, n_trades, win_rate) for a single OOS window.

    Trade rule: at each bar with |score|>=threshold, take a position; close after
    FORWARD_BARS bars. Position return = sign(score) * fwd_ret_4h. We sum returns
    multiplicatively (compounding) for fairness.
    """
    if p95 <= 0:
        return 0.0, 0, 0.0
    scores = np.clip(preds / p95 * 100.0, -100.0, 100.0)
    actual = test_df["fwd_ret_4h"].to_numpy()
    side = np.where(scores >= threshold, 1, np.where(scores <= -threshold, -1, 0))
    mask = side != 0
    if not mask.any():
        return 0.0, 0, 0.0
    trade_rets = side[mask] * actual[mask]
    cum_pct = (np.exp(trade_rets.sum()) - 1.0) * 100.0
    wr = float((trade_rets > 0).mean()) if len(trade_rets) else 0.0
    return float(cum_pct), int(mask.sum()), wr


def walk_forward(df: pd.DataFrame, train_days: int, test_days: int) -> list[WindowResult]:
    df = df.sort_values("ts").reset_index(drop=True)
    ts_min, ts_max = int(df["ts"].min()), int(df["ts"].max())

    train_ms = train_days * DAY_MS
    test_ms = test_days * DAY_MS
    step_ms = test_ms

    results: list[WindowResult] = []
    cur = ts_min + train_ms
    while cur + test_ms <= ts_max:
        tr_start, tr_end = cur - train_ms, cur
        te_start, te_end = cur, cur + test_ms

        tr = df[(df["ts"] >= tr_start) & (df["ts"] < tr_end)]
        te = df[(df["ts"] >= te_start) & (df["ts"] < te_end)]

        if len(tr) < 500 or len(te) < 50:
            cur += step_ms
            continue

        model = _make_xgb()
        model.fit(tr[FEATURE_COLS], tr[TARGET_COL], sample_weight=tr[WEIGHT_COL])

        # Calibration: 95th pct of |predictions on training set|
        tr_pred = model.predict(tr[FEATURE_COLS])
        p95 = float(np.quantile(np.abs(tr_pred), 0.95)) or 1e-9
        is_ret, _, _ = _simulate_window(tr.assign(fwd_ret_4h=tr["fwd_ret_4h"]), tr_pred, p95)

        te_pred = model.predict(te[FEATURE_COLS])
        oos_ret, n_trades, wr = _simulate_window(te, te_pred, p95)

        r = WindowResult(
            train_start=tr_start, train_end=tr_end,
            test_start=te_start, test_end=te_end,
            n_train=len(tr), n_test=len(te),
            n_trades=n_trades,
            is_return_pct=is_ret,
            oos_return_pct=oos_ret,
            oos_wr=wr,
            pred_p95=p95,
        )
        results.append(r)
        td = pd.to_datetime(te_start, unit="ms", utc=True).strftime("%Y-%m-%d")
        print(f"  [{td}]  train={len(tr):>5}  test={len(te):>4}  trades={n_trades:>4}"
              f"  IS={is_ret:+6.2f}%  OOS={oos_ret:+6.2f}%  WR={wr*100:5.1f}%  p95={p95:.4f}")
        cur += step_ms

    return results


def _train_final(df: pd.DataFrame):
    model = _make_xgb()
    df = df.sort_values("ts")
    model.fit(df[FEATURE_COLS], df[TARGET_COL], sample_weight=df[WEIGHT_COL])
    pred = model.predict(df[FEATURE_COLS])
    p95 = float(np.quantile(np.abs(pred), 0.95)) or 1e-9
    return model, p95


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-days", type=int, default=180)
    ap.add_argument("--test-days", type=int, default=14)
    args = ap.parse_args()

    if not DATASET.exists():
        raise SystemExit(f"missing {DATASET} — run build_features then build_labels first")

    df = pd.read_parquet(DATASET)
    # Only require label + weight non-null. XGBoost handles NaN features natively
    # (important: OI features are NaN before the snapshotter started ~3 weeks ago).
    df = df.dropna(subset=[TARGET_COL, WEIGHT_COL]).reset_index(drop=True)
    print(f"loaded {len(df)} labelled rows  ({df['coin'].nunique()} coins)")
    nan_pct = df[FEATURE_COLS].isna().mean() * 100
    n_with_nan = (nan_pct > 0).sum()
    if n_with_nan:
        print(f"feature NaN coverage (top 5):")
        for col, pct in nan_pct.sort_values(ascending=False).head(5).items():
            print(f"    {col:<22} {pct:5.1f}% NaN")
    print(f"date range: "
          f"{pd.to_datetime(df['ts'].min(), unit='ms', utc=True).strftime('%Y-%m-%d')} → "
          f"{pd.to_datetime(df['ts'].max(), unit='ms', utc=True).strftime('%Y-%m-%d')}")

    print(f"\n[walk-forward]  train={args.train_days}d  test={args.test_days}d")
    results = walk_forward(df, args.train_days, args.test_days)
    if not results:
        raise SystemExit("no walk-forward windows produced — dataset too short")

    arr_oos = np.array([r.oos_return_pct for r in results])
    arr_is = np.array([r.is_return_pct for r in results])
    n_prof = int((arr_oos > 0).sum())
    avg_oos = float(arr_oos.mean())
    sum_oos = float(arr_oos.sum())
    avg_is = float(arr_is.mean())
    decay = 1.0 - (avg_oos / avg_is) if avg_is > 0 else float("inf")
    avg_wr = float(np.mean([r.oos_wr for r in results]))
    total_trades = int(sum(r.n_trades for r in results))

    print("\n" + "=" * 70)
    print("WALK-FORWARD SUMMARY")
    print("=" * 70)
    print(f"  windows:           {len(results)}")
    print(f"  profitable:        {n_prof} / {len(results)}")
    print(f"  avg OOS return:    {avg_oos:+.2f}% / {args.test_days}d")
    print(f"  sum OOS return:    {sum_oos:+.2f}%")
    print(f"  avg IS return:     {avg_is:+.2f}%")
    print(f"  IS→OOS decay:      {decay*100:.1f}%")
    print(f"  avg OOS WR:        {avg_wr*100:.1f}%")
    print(f"  total OOS trades:  {total_trades}")

    # Gate
    print("\nGATE (deploy iff avg OOS > +2.28% AND decay < 70%):")
    gate_ret = avg_oos > GATE_OOS_AVG_PCT_PER_2WK
    gate_dec = decay < GATE_DECAY_MAX
    verdict = "PASS  → safe to deploy" if (gate_ret and gate_dec) else "FAIL  → DO NOT deploy"
    print(f"  avg OOS  {avg_oos:+.2f}% > {GATE_OOS_AVG_PCT_PER_2WK}%   ?  {'YES' if gate_ret else 'NO'}")
    print(f"  decay    {decay*100:.1f}% < {GATE_DECAY_MAX*100:.0f}%        ?  {'YES' if gate_dec else 'NO'}")
    print(f"  → {verdict}")

    # Save final model
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    model, p95 = _train_final(df)
    model_path = MODEL_DIR / "xgb_scorer.json"
    meta_path = MODEL_DIR / "xgb_scorer.meta.json"
    model.save_model(str(model_path))
    meta = {
        "feature_cols": FEATURE_COLS,
        "target_col": TARGET_COL,
        "weight_col": WEIGHT_COL,
        "calibration_p95_abs_pred": p95,
        "trained_at_ms": int(pd.Timestamp.utcnow().timestamp() * 1000),
        "n_train_rows": len(df),
        "coins": sorted(df["coin"].unique().tolist()),
        "wf_summary": {
            "windows": len(results),
            "profitable": n_prof,
            "avg_oos_pct": avg_oos,
            "sum_oos_pct": sum_oos,
            "avg_is_pct": avg_is,
            "decay": decay,
            "avg_wr": avg_wr,
            "total_trades": total_trades,
        },
        "gate": {
            "passed": bool(gate_ret and gate_dec),
            "avg_oos_threshold": GATE_OOS_AVG_PCT_PER_2WK,
            "decay_threshold": GATE_DECAY_MAX,
        },
        "wf_windows": [asdict(r) for r in results],
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    print(f"\nsaved model → {model_path}")
    print(f"saved meta  → {meta_path}")


if __name__ == "__main__":
    main()
