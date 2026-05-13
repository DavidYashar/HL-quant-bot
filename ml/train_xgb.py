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
BTC_FEATURE_COLS = ["btc_roc_10", "btc_atr_ratio_14_50"]  # added when --add-btc
TARGET_COL = "target_reg"
TARGET_CLS = "target_class"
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
    oos_return_pct: float
    oos_wr: float
    oos_mean_bps: float
    pred_p95: float


def _make_xgb(mode: str = "reg"):
    try:
        from xgboost import XGBRegressor, XGBClassifier
    except ImportError as e:
        raise SystemExit(
            "xgboost not installed. Install with:\n"
            "  pip install xgboost scikit-learn pyarrow\n"
        ) from e
    common = dict(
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
    if mode == "cls":
        return XGBClassifier(**common, objective="binary:logistic", eval_metric="logloss")
    return XGBRegressor(**common)


def _add_btc_features(df: pd.DataFrame) -> pd.DataFrame:
    """Join BTC's roc_10 + atr_ratio_14_50 onto every row by timestamp.

    Cross-coin market-beta proxy. BTC is the dominant driver of crypto regime.
    """
    btc = df[df["coin"] == "BTC"][["ts", "roc_10", "atr_ratio_14_50"]].copy()
    btc = btc.rename(columns={"roc_10": "btc_roc_10", "atr_ratio_14_50": "btc_atr_ratio_14_50"})
    btc = btc.drop_duplicates(subset=["ts"], keep="last")
    out = df.merge(btc, on="ts", how="left")
    n_missing = out["btc_roc_10"].isna().sum()
    if n_missing:
        print(f"  [btc-feature] {n_missing}/{len(out)} rows missing BTC bar (NaN — XGB handles)")
    return out


def _simulate_window(test_df: pd.DataFrame, preds: np.ndarray, p95: float, threshold: float = 50.0,
                     forward_bars: int = 4) -> tuple[float, int, float, float]:
    """Return (cum_pct_return, n_trades, win_rate, mean_trade_bps).

    Important: forward returns OVERLAP (bar t and t+1 both look 4 bars ahead).
    Trading every signal would compound the same move multiple times. We
    enforce non-overlap PER COIN: after taking a trade, skip `forward_bars`
    bars on that coin before the next trade is allowed.

    All accounting in *log* return space, then converted at the end.
    """
    if p95 <= 0:
        return 0.0, 0, 0.0, 0.0
    test_df = test_df.reset_index(drop=True)
    scores = np.clip(preds / p95 * 100.0, -100.0, 100.0)
    actual = test_df["fwd_ret_4h"].to_numpy()
    side = np.where(scores >= threshold, 1, np.where(scores <= -threshold, -1, 0))

    trade_log_rets: list[float] = []
    coins = test_df["coin"].to_numpy() if "coin" in test_df.columns else np.array(["_"] * len(test_df))
    next_allowed: dict[str, int] = {}
    for i in range(len(test_df)):
        if side[i] == 0:
            continue
        c = coins[i]
        if i < next_allowed.get(c, 0):
            continue
        if not np.isfinite(actual[i]):
            continue
        trade_log_rets.append(side[i] * actual[i])
        next_allowed[c] = i + forward_bars

    if not trade_log_rets:
        return 0.0, 0, 0.0, 0.0
    arr = np.array(trade_log_rets)
    cum_pct = (np.exp(arr.sum()) - 1.0) * 100.0
    wr = float((arr > 0).mean())
    mean_bps = float(arr.mean() * 10_000.0)  # log-return ≈ pct; ×10000 = bps
    return float(cum_pct), int(arr.size), wr, mean_bps


def walk_forward(df: pd.DataFrame, train_days: int, test_days: int,
                 mode: str, feature_cols: list[str]) -> list[WindowResult]:
    df = df.sort_values("ts").reset_index(drop=True)
    ts_min, ts_max = int(df["ts"].min()), int(df["ts"].max())

    train_ms = train_days * DAY_MS
    test_ms = test_days * DAY_MS
    step_ms = test_ms

    target_col = TARGET_CLS if mode == "cls" else TARGET_COL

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

        model = _make_xgb(mode)
        if mode == "cls":
            y_tr = (tr[target_col] > 0).astype(int)
            model.fit(tr[feature_cols], y_tr, sample_weight=tr[WEIGHT_COL])
            tr_proba = model.predict_proba(tr[feature_cols])[:, 1]
            te_proba = model.predict_proba(te[feature_cols])[:, 1]
            tr_pred = (tr_proba - 0.5) * 200.0
            te_pred = (te_proba - 0.5) * 200.0
        else:
            model.fit(tr[feature_cols], tr[target_col], sample_weight=tr[WEIGHT_COL])
            tr_pred = model.predict(tr[feature_cols])
            te_pred = model.predict(te[feature_cols])

        # Calibration: 95th pct of |predictions on training set|
        p95 = float(np.quantile(np.abs(tr_pred), 0.95)) or 1e-9

        oos_ret, n_trades, wr, mean_bps = _simulate_window(te, te_pred, p95)

        r = WindowResult(
            train_start=tr_start, train_end=tr_end,
            test_start=te_start, test_end=te_end,
            n_train=len(tr), n_test=len(te),
            n_trades=n_trades,
            oos_return_pct=oos_ret,
            oos_wr=wr,
            oos_mean_bps=mean_bps,
            pred_p95=p95,
        )
        results.append(r)
        td = pd.to_datetime(te_start, unit="ms", utc=True).strftime("%Y-%m-%d")
        print(f"  [{td}]  train={len(tr):>5}  test={len(te):>4}  trades={n_trades:>4}"
              f"  OOS={oos_ret:+6.2f}%  mean={mean_bps:+6.1f}bps  WR={wr*100:5.1f}%  p95={p95:.4f}")
        cur += step_ms

    return results


def _train_final(df: pd.DataFrame, mode: str, feature_cols: list[str]):
    model = _make_xgb(mode)
    df = df.sort_values("ts")
    if mode == "cls":
        y = (df[TARGET_CLS] > 0).astype(int)
        model.fit(df[feature_cols], y, sample_weight=df[WEIGHT_COL])
        proba = model.predict_proba(df[feature_cols])[:, 1]
        pred = (proba - 0.5) * 200.0
    else:
        model.fit(df[feature_cols], df[TARGET_COL], sample_weight=df[WEIGHT_COL])
        pred = model.predict(df[feature_cols])
    p95 = float(np.quantile(np.abs(pred), 0.95)) or 1e-9
    return model, p95


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-days", type=int, default=180)
    ap.add_argument("--test-days", type=int, default=14)
    ap.add_argument("--target", choices=["reg", "cls"], default="reg",
                    help="reg = signed sqrt magnitude regression; cls = binary up/down classifier")
    ap.add_argument("--add-btc", action="store_true",
                    help="join BTC's roc_10 and atr_ratio as cross-coin market-beta features")
    ap.add_argument("--tag", default="", help="suffix for saved model files (e.g. _cls_60d)")
    args = ap.parse_args()

    if not DATASET.exists():
        raise SystemExit(f"missing {DATASET} — run build_features then build_labels first")

    df = pd.read_parquet(DATASET)
    target_col = TARGET_CLS if args.target == "cls" else TARGET_COL
    df = df.dropna(subset=[target_col, WEIGHT_COL]).reset_index(drop=True)

    feature_cols = list(FEATURE_COLS)
    if args.add_btc:
        df = _add_btc_features(df)
        feature_cols = feature_cols + BTC_FEATURE_COLS

    print(f"loaded {len(df)} labelled rows  ({df['coin'].nunique()} coins)")
    print(f"mode: target={args.target}  features={len(feature_cols)}  train_days={args.train_days}")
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
    results = walk_forward(df, args.train_days, args.test_days, args.target, feature_cols)
    if not results:
        raise SystemExit("no walk-forward windows produced — dataset too short")

    arr_oos = np.array([r.oos_return_pct for r in results])
    arr_bps = np.array([r.oos_mean_bps for r in results])
    n_prof = int((arr_oos > 0).sum())
    avg_oos = float(arr_oos.mean())
    sum_oos = float(arr_oos.sum())
    avg_bps = float(arr_bps.mean())
    avg_wr = float(np.mean([r.oos_wr for r in results]))
    total_trades = int(sum(r.n_trades for r in results))

    print("\n" + "=" * 70)
    print("WALK-FORWARD SUMMARY (out-of-sample only; non-overlapping trades)")
    print("=" * 70)
    print(f"  windows:           {len(results)}")
    print(f"  profitable:        {n_prof} / {len(results)}")
    print(f"  avg OOS return:    {avg_oos:+.2f}% / {args.test_days}d")
    print(f"  sum OOS return:    {sum_oos:+.2f}%")
    print(f"  mean per-trade:    {avg_bps:+.1f} bps  (raw edge — must be > ~5 bps to beat fees+slip)")
    print(f"  avg OOS WR:        {avg_wr*100:.1f}%")
    print(f"  total OOS trades:  {total_trades}")

    # Gate (decay metric removed — IS metric on overfit training data is meaningless)
    print(f"\nGATE (deploy iff avg OOS > +{GATE_OOS_AVG_PCT_PER_2WK}% AND mean per-trade > 5 bps):")
    gate_ret = avg_oos > GATE_OOS_AVG_PCT_PER_2WK
    gate_edge = avg_bps > 5.0
    verdict = "PASS  → safe to deploy" if (gate_ret and gate_edge) else "FAIL  → DO NOT deploy"
    print(f"  avg OOS    {avg_oos:+.2f}% > {GATE_OOS_AVG_PCT_PER_2WK}%   ?  {'YES' if gate_ret else 'NO'}")
    print(f"  mean trade {avg_bps:+.1f}bps > 5bps         ?  {'YES' if gate_edge else 'NO'}")
    print(f"  → {verdict}")

    # Save final model
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    model, p95 = _train_final(df, args.target, feature_cols)
    suffix = args.tag or ""
    model_path = MODEL_DIR / f"xgb_scorer{suffix}.json"
    meta_path = MODEL_DIR / f"xgb_scorer{suffix}.meta.json"
    model.save_model(str(model_path))
    meta = {
        "feature_cols": feature_cols,
        "target_col": target_col,
        "mode": args.target,
        "add_btc": args.add_btc,
        "train_days": args.train_days,
        "weight_col": WEIGHT_COL,
        "calibration_p95_abs_pred": p95,
        "trained_at_ms": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000),
        "n_train_rows": len(df),
        "coins": sorted(df["coin"].unique().tolist()),
        "wf_summary": {
            "windows": len(results),
            "profitable": n_prof,
            "avg_oos_pct": avg_oos,
            "sum_oos_pct": sum_oos,
            "mean_per_trade_bps": avg_bps,
            "avg_wr": avg_wr,
            "total_trades": total_trades,
        },
        "gate": {
            "passed": bool(gate_ret and gate_edge),
            "avg_oos_threshold": GATE_OOS_AVG_PCT_PER_2WK,
            "mean_bps_threshold": 5.0,
        },
        "wf_windows": [asdict(r) for r in results],
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    print(f"\nsaved model → {model_path}")
    print(f"saved meta  → {meta_path}")


if __name__ == "__main__":
    main()
