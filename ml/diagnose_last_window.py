"""Diagnose the most recent walk-forward window in detail.

Trains ONE XGBRegressor on the last `train_days` (default 180) ending
`test_days` (default 14) ago, then evaluates on the held-out tail and prints:

  1. Overall OOS metrics (sanity vs. train_xgb.py output)
  2. Feature importances (gain) — what is the model relying on?
  3. Per-coin OOS bps + WR + n_trades — is anti-edge uniform or concentrated?
  4. Score-bucket WR — does WR rise with |score|? (discriminative power test)
  5. Direction confusion matrix (predicted-up vs actual-up among |score|>=50)

Usage:
  python -m ml.diagnose_last_window
  python -m ml.diagnose_last_window --train-days 60 --target cls --add-btc
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from ml.train_xgb import (
    DATASET, FEATURE_COLS, BTC_FEATURE_COLS,
    TARGET_COL, TARGET_CLS, WEIGHT_COL, DAY_MS,
    _make_xgb, _add_btc_features, _simulate_window,
)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-days", type=int, default=180)
    ap.add_argument("--test-days", type=int, default=14)
    ap.add_argument("--target", choices=["reg", "cls"], default="reg")
    ap.add_argument("--add-btc", action="store_true")
    args = ap.parse_args()

    if not DATASET.exists():
        raise SystemExit(f"missing {DATASET}")

    df = pd.read_parquet(DATASET)
    target_col = TARGET_CLS if args.target == "cls" else TARGET_COL
    df = df.dropna(subset=[target_col, WEIGHT_COL]).reset_index(drop=True)

    feature_cols = list(FEATURE_COLS)
    if args.add_btc:
        df = _add_btc_features(df)
        feature_cols = feature_cols + BTC_FEATURE_COLS

    df = df.sort_values("ts").reset_index(drop=True)
    ts_max = int(df["ts"].max())
    te_end = ts_max + 1
    te_start = te_end - args.test_days * DAY_MS
    tr_end = te_start
    tr_start = tr_end - args.train_days * DAY_MS

    tr = df[(df["ts"] >= tr_start) & (df["ts"] < tr_end)].copy()
    te = df[(df["ts"] >= te_start) & (df["ts"] < te_end)].copy()

    print(f"target={args.target}  add_btc={args.add_btc}  features={len(feature_cols)}")
    print(f"train: {pd.to_datetime(tr_start, unit='ms', utc=True).strftime('%Y-%m-%d')} → "
          f"{pd.to_datetime(tr_end, unit='ms', utc=True).strftime('%Y-%m-%d')}  "
          f"({len(tr)} rows, {tr['coin'].nunique()} coins)")
    print(f"test : {pd.to_datetime(te_start, unit='ms', utc=True).strftime('%Y-%m-%d')} → "
          f"{pd.to_datetime(te_end, unit='ms', utc=True).strftime('%Y-%m-%d')}  "
          f"({len(te)} rows, {te['coin'].nunique()} coins)")

    model = _make_xgb(args.target)
    if args.target == "cls":
        y_tr = (tr[target_col] > 0).astype(int)
        model.fit(tr[feature_cols], y_tr, sample_weight=tr[WEIGHT_COL])
        tr_pred = (model.predict_proba(tr[feature_cols])[:, 1] - 0.5) * 200.0
        te_pred = (model.predict_proba(te[feature_cols])[:, 1] - 0.5) * 200.0
    else:
        model.fit(tr[feature_cols], tr[target_col], sample_weight=tr[WEIGHT_COL])
        tr_pred = model.predict(tr[feature_cols])
        te_pred = model.predict(te[feature_cols])

    p95 = float(np.quantile(np.abs(tr_pred), 0.95)) or 1e-9
    scores = np.clip(te_pred / p95 * 100.0, -100.0, 100.0)
    te["score"] = scores

    # ----- 1. overall OOS metrics -----
    oos_ret, n_trades, wr, mean_bps = _simulate_window(te, te_pred, p95)
    print("\n" + "=" * 70)
    print("1. OVERALL OOS")
    print("=" * 70)
    print(f"  cum return:     {oos_ret:+.2f}%")
    print(f"  n_trades:       {n_trades}")
    print(f"  WR:             {wr*100:.1f}%")
    print(f"  mean per-trade: {mean_bps:+.1f} bps")
    print(f"  pred p95:       {p95:.4f}")

    # ----- 2. feature importances -----
    print("\n" + "=" * 70)
    print("2. FEATURE IMPORTANCES (gain)")
    print("=" * 70)
    booster = model.get_booster()
    imp = booster.get_score(importance_type="gain")
    # xgboost names features f0, f1, ... — map back
    name_map = {f"f{i}": c for i, c in enumerate(feature_cols)}
    rows = sorted(
        [(name_map.get(k, k), v) for k, v in imp.items()],
        key=lambda x: x[1], reverse=True,
    )
    total = sum(v for _, v in rows) or 1.0
    for name, gain in rows:
        pct = gain / total * 100
        bar = "█" * int(pct / 2)
        print(f"  {name:<24} {pct:5.1f}%  {bar}")
    missing = [c for c in feature_cols if c not in [n for n, _ in rows]]
    if missing:
        print(f"  unused: {missing}")

    # ----- 3. per-coin OOS -----
    print("\n" + "=" * 70)
    print("3. PER-COIN OOS BREAKDOWN")
    print("=" * 70)
    print(f"  {'coin':<12} {'trades':>7} {'WR':>7} {'cum%':>9} {'mean bps':>10}")
    print(f"  {'-'*12} {'-'*7} {'-'*7} {'-'*9} {'-'*10}")
    coin_rows = []
    for coin, sub in te.groupby("coin"):
        sub_pred = sub["score"].to_numpy() * p95 / 100.0  # invert to raw
        cum, n, w, bps = _simulate_window(sub, sub_pred, p95)
        coin_rows.append((coin, n, w, cum, bps))
    for coin, n, w, cum, bps in sorted(coin_rows, key=lambda x: x[4]):
        marker = " ← worst" if bps == min(r[4] for r in coin_rows) else (
            " ← best " if bps == max(r[4] for r in coin_rows) else "")
        print(f"  {coin:<12} {n:>7} {w*100:>6.1f}% {cum:>+8.2f}% {bps:>+9.1f}{marker}")

    # ----- 4. score-bucket WR (discriminative power) -----
    print("\n" + "=" * 70)
    print("4. SCORE-BUCKET WR (does confidence predict accuracy?)")
    print("=" * 70)
    print("  If WR rises monotonically with |score|, model has signal.")
    print("  If WR flat or inverted, model is just noise / anti-signal.\n")
    abs_score = np.abs(scores)
    actual = te["fwd_ret_4h"].to_numpy()
    side = np.sign(scores)
    realized = side * actual  # positive => correct directional bet
    # bucket by |score|
    buckets = [(0, 25), (25, 50), (50, 75), (75, 100)]
    print(f"  {'|score|':<10} {'n':>6} {'WR':>7} {'mean bps':>10}")
    for lo, hi in buckets:
        mask = (abs_score >= lo) & (abs_score < hi if hi < 100 else abs_score <= hi)
        mask &= np.isfinite(realized)
        if mask.sum() == 0:
            print(f"  {lo:>2}-{hi:<6} {0:>6}     —          —")
            continue
        r = realized[mask]
        active = r[side[mask] != 0]
        if active.size == 0:
            print(f"  {lo:>2}-{hi:<6} {mask.sum():>6}     —    (no directional bets)")
            continue
        wr_b = float((active > 0).mean())
        bps_b = float(active.mean() * 10_000)
        print(f"  {lo:>2}-{hi:<6} {active.size:>6} {wr_b*100:>6.1f}% {bps_b:>+9.1f}")

    # ----- 5. confusion matrix on |score|>=50 -----
    print("\n" + "=" * 70)
    print("5. CONFUSION MATRIX (|score|>=50, valid actuals)")
    print("=" * 70)
    mask = (abs_score >= 50) & np.isfinite(actual)
    pred_up = scores[mask] > 0
    act_up = actual[mask] > 0
    tp = int(((pred_up) & (act_up)).sum())
    fn = int(((~pred_up) & (act_up)).sum())
    fp = int(((pred_up) & (~act_up)).sum())
    tn = int(((~pred_up) & (~act_up)).sum())
    total_n = tp + fn + fp + tn
    if total_n == 0:
        print("  no |score|>=50 signals in test window")
    else:
        print(f"                  actual UP    actual DOWN")
        print(f"  pred UP        {tp:>10}    {fp:>10}")
        print(f"  pred DOWN      {fn:>10}    {tn:>10}")
        long_wr = tp / (tp + fp) if (tp + fp) else 0.0
        short_wr = tn / (tn + fn) if (tn + fn) else 0.0
        print(f"\n  LONG  WR (pred-up correct):   {long_wr*100:.1f}%  ({tp}/{tp+fp})")
        print(f"  SHORT WR (pred-down correct): {short_wr*100:.1f}%  ({tn}/{tn+fn})")
        print(f"  base rate (actual UP):        {(tp+fn)/total_n*100:.1f}%")


if __name__ == "__main__":
    main()
