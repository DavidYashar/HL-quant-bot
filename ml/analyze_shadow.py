"""Analyze shadow logger predictions vs realized forward returns.

Reads `live_logs/ml_shadow.jsonl`, joins each record's `candle_ts` against
the warehouse `candles_1h` table to compute the realized 4-bar (4h) forward
return, then compares trade-decision strategies:

  rule_default       : |rule_score| >= 50 (default threshold)
  rule_overridden    : |rule_score| >= per-coin override threshold (current live)
  ml_50              : |ml_score| >= 50
  ml_75              : |ml_score| >= 75 (high-confidence)
  hybrid_50          : rule_default fires AND ml_50 fires AND sides agree
  hybrid_75          : rule_default fires AND ml_75 fires AND sides agree
  hybrid_75_override : rule_overridden fires AND ml_75 fires AND sides agree

Per-coin and overall summary tables. Optional --since to limit to recent N
days. Optional --hours-forward to test other horizons (default 4 = match
the model's training horizon).

Usage:
    python -m ml.analyze_shadow
    python -m ml.analyze_shadow --since-days 5
    python -m ml.analyze_shadow --hours-forward 4 --min-trades 5
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

from warehouse import db, reader

LOG_PATH = Path(__file__).resolve().parent.parent / "live_logs" / "ml_shadow.jsonl"


def _load_records(path: Path, since_ms: int | None) -> pd.DataFrame:
    rows = []
    if not path.exists():
        raise SystemExit(f"shadow log not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if since_ms and r.get("ts_run", 0) < since_ms:
                continue
            rows.append(r)
    if not rows:
        raise SystemExit("no shadow records in time window")
    return pd.DataFrame(rows)


def _join_forward_returns(df: pd.DataFrame, hours_forward: int) -> pd.DataFrame:
    """Look up each (coin, candle_ts) in warehouse and compute forward log-return."""
    coins = df["coin"].unique().tolist()
    fwd_map: dict[tuple[str, int], float] = {}

    with db.connect() as conn:
        for coin in coins:
            candles = reader.load_candles(conn, "candles_1h", coin)
            if candles.empty:
                continue
            candles = candles.sort_values("timestamp").drop_duplicates("timestamp")
            candles = candles.set_index("timestamp")
            for ct in df.loc[df["coin"] == coin, "candle_ts"].unique():
                ct = int(ct)
                future_ts = ct + hours_forward * 3_600_000
                # require both bars present
                if ct in candles.index and future_ts in candles.index:
                    c0 = float(candles.at[ct, "close"])
                    c1 = float(candles.at[future_ts, "close"])
                    if c0 > 0 and c1 > 0 and np.isfinite(c0) and np.isfinite(c1):
                        fwd_map[(coin, ct)] = float(np.log(c1 / c0))

    df["fwd_logret"] = df.apply(
        lambda r: fwd_map.get((r["coin"], int(r["candle_ts"]))), axis=1
    )
    return df


def _strategy_mask(df: pd.DataFrame, name: str) -> pd.Series:
    """Boolean mask for whether a strategy would have placed a trade on each row."""
    rs = df["rule_score"].astype(float)
    ms = df["ml_score"].astype(float)
    rside = df["rule_side"].fillna("").str.lower()
    mside = df["ml_side"].fillna("").str.lower()
    rth_def = df["rule_th_default"].astype(float)
    rth_ovr = df["rule_th_override"].astype(float)

    rule_def_fires = (rs.abs() >= rth_def) & rside.isin(["long", "short"])
    rule_ovr_fires = (rs.abs() >= rth_ovr) & rside.isin(["long", "short"])
    ml50_fires = (ms.abs() >= 50.0) & mside.isin(["long", "short"])
    ml75_fires = (ms.abs() >= 75.0) & mside.isin(["long", "short"])
    sides_agree = (rside == mside) & rside.isin(["long", "short"])

    return {
        "rule_default":        rule_def_fires,
        "rule_overridden":     rule_ovr_fires,
        "ml_50":               ml50_fires,
        "ml_75":               ml75_fires,
        "hybrid_50":           rule_def_fires & ml50_fires & sides_agree,
        "hybrid_75":           rule_def_fires & ml75_fires & sides_agree,
        "hybrid_75_override":  rule_ovr_fires & ml75_fires & sides_agree,
    }[name]


def _strategy_direction(df: pd.DataFrame, name: str) -> pd.Series:
    """+1 for long, -1 for short, 0 for no trade — used to multiply fwd_logret."""
    rside = df["rule_side"].fillna("").str.lower()
    mside = df["ml_side"].fillna("").str.lower()
    if name in ("rule_default", "rule_overridden"):
        s = rside
    elif name in ("ml_50", "ml_75"):
        s = mside
    else:  # hybrids — rule and ml agree by construction, use rule
        s = rside
    return s.map({"long": 1, "short": -1}).fillna(0).astype(int)


STRATEGIES = [
    "rule_default", "rule_overridden",
    "ml_50", "ml_75",
    "hybrid_50", "hybrid_75", "hybrid_75_override",
]


def _strategy_stats(df: pd.DataFrame, name: str, dedup_hours: int = 0) -> dict:
    mask = _strategy_mask(df, name)
    direction = _strategy_direction(df, name)
    # require both: a trade decision AND a valid realized return
    valid = mask & df["fwd_logret"].notna() & (direction != 0)

    if dedup_hours > 0 and valid.any():
        # Enforce non-overlap per coin: after a fire, skip subsequent fires within
        # `dedup_hours` hours so 4h-horizon trades don't double-count overlapping bars.
        dedup_ms = dedup_hours * 3_600_000
        sub = df.loc[valid, ["coin", "candle_ts"]].copy()
        sub["candle_ts"] = sub["candle_ts"].astype("int64")
        sub = sub.sort_values(["coin", "candle_ts"])
        keep_idx = []
        last_ts_per_coin: dict[str, int] = {}
        for idx, row in sub.iterrows():
            c = row["coin"]; ts = int(row["candle_ts"])
            if c not in last_ts_per_coin or ts - last_ts_per_coin[c] >= dedup_ms:
                keep_idx.append(idx)
                last_ts_per_coin[c] = ts
        keep_mask = pd.Series(False, index=df.index)
        keep_mask.loc[keep_idx] = True
        valid = valid & keep_mask

    n = int(valid.sum())
    if n == 0:
        return {"strategy": name, "n_trades": 0, "wr_pct": float("nan"),
                "mean_bps": float("nan"), "sum_pct": float("nan"),
                "median_bps": float("nan"), "max_bps": float("nan"), "min_bps": float("nan")}
    realized = (direction[valid] * df.loc[valid, "fwd_logret"]).astype(float)
    wr = float((realized > 0).mean()) * 100
    mean_bps = float(realized.mean()) * 10_000
    sum_pct = float((np.exp(realized.sum()) - 1.0)) * 100
    return {
        "strategy": name,
        "n_trades": n,
        "wr_pct": wr,
        "mean_bps": mean_bps,
        "sum_pct": sum_pct,
        "median_bps": float(realized.median()) * 10_000,
        "max_bps": float(realized.max()) * 10_000,
        "min_bps": float(realized.min()) * 10_000,
    }


def _print_table(rows: list[dict], title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)
    print(f"  {'strategy':<22} {'n':>5} {'WR%':>6} {'mean bps':>9} "
          f"{'median':>8} {'sum%':>8} {'min bps':>9} {'max bps':>9}")
    print(f"  {'-'*22} {'-'*5} {'-'*6} {'-'*9} {'-'*8} {'-'*8} {'-'*9} {'-'*9}")
    for r in rows:
        if r["n_trades"] == 0:
            print(f"  {r['strategy']:<22} {0:>5}     —         —        —        —         —         —")
            continue
        bps_marker = "★" if r["mean_bps"] > 5 and r["wr_pct"] > 51 else " "
        print(f"  {r['strategy']:<22} {r['n_trades']:>5} {r['wr_pct']:>5.1f}% "
              f"{r['mean_bps']:>+8.1f} {r['median_bps']:>+7.1f} "
              f"{r['sum_pct']:>+7.2f}% {r['min_bps']:>+8.1f} {r['max_bps']:>+8.1f} {bps_marker}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-days", type=float, default=None,
                    help="only analyze records from the last N days")
    ap.add_argument("--hours-forward", type=int, default=4,
                    help="forward horizon in hours (default 4 = model's training target)")
    ap.add_argument("--min-trades", type=int, default=1,
                    help="suppress per-coin rows with fewer trades than this")
    ap.add_argument("--dedup-hours", type=int, default=4,
                    help="enforce non-overlap per coin (default 4 = matches fwd horizon). 0 disables.")
    ap.add_argument("--log", default=str(LOG_PATH),
                    help="path to shadow JSONL (default live_logs/ml_shadow.jsonl)")
    args = ap.parse_args()

    since_ms = None
    if args.since_days:
        since_ms = int((pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=args.since_days)).timestamp() * 1000)

    log_path = Path(args.log)
    df = _load_records(log_path, since_ms)
    n_total = len(df)
    n_coins = df["coin"].nunique()
    ts_min = pd.to_datetime(df["ts_run"].min(), unit="ms", utc=True).strftime("%Y-%m-%d %H:%M")
    ts_max = pd.to_datetime(df["ts_run"].max(), unit="ms", utc=True).strftime("%Y-%m-%d %H:%M")
    print(f"loaded {n_total} shadow records across {n_coins} coins")
    print(f"window: {ts_min} → {ts_max} UTC")

    print(f"\njoining warehouse for {args.hours_forward}h forward returns...")
    df = _join_forward_returns(df, args.hours_forward)
    n_with_fwd = int(df["fwd_logret"].notna().sum())
    print(f"  matched fwd return for {n_with_fwd}/{n_total} records "
          f"({n_with_fwd/n_total*100:.1f}%)")
    print(f"  unmatched are typically too recent — next bar hasn't closed yet")

    # ── overall table — raw (every hourly signal counted) ──
    overall_raw = [_strategy_stats(df, s, dedup_hours=0) for s in STRATEGIES]
    _print_table(overall_raw, "OVERALL — RAW (every hourly signal; overlap inflates n)")

    # ── overall table — deduplicated (1 trade per coin per dedup_hours) ──
    overall = [_strategy_stats(df, s, dedup_hours=args.dedup_hours) for s in STRATEGIES]
    _print_table(overall, f"OVERALL — DEDUPED (1 trade per coin per {args.dedup_hours}h, unbiased)")

    # ── per-coin breakdown for the key strategies ──
    print("\n" + "=" * 78)
    print("PER-COIN BREAKDOWN — hybrid_75 vs rule_default vs ml_75")
    print("=" * 78)
    print(f"  {'coin':<12} | "
          f"{'rule_def n/WR/bps':<22} | {'ml_75 n/WR/bps':<22} | {'hybrid_75 n/WR/bps':<22}")
    print(f"  {'-'*12}-+-{'-'*22}-+-{'-'*22}-+-{'-'*22}")
    coin_summary = []
    for coin, sub in df.groupby("coin"):
        rd = _strategy_stats(sub, "rule_default", dedup_hours=args.dedup_hours)
        m75 = _strategy_stats(sub, "ml_75", dedup_hours=args.dedup_hours)
        h75 = _strategy_stats(sub, "hybrid_75", dedup_hours=args.dedup_hours)
        coin_summary.append((coin, rd, m75, h75))

    def fmt(s):
        if s["n_trades"] == 0:
            return f"{0:>3}  —          —"
        return f"{s['n_trades']:>3}  {s['wr_pct']:>4.0f}%   {s['mean_bps']:>+6.1f}"

    for coin, rd, m75, h75 in sorted(coin_summary, key=lambda x: -(x[3]["mean_bps"] if x[3]["n_trades"] else -999)):
        # suppress noisy rows
        if all(s["n_trades"] < args.min_trades for s in (rd, m75, h75)):
            continue
        print(f"  {coin:<12} | {fmt(rd):<22} | {fmt(m75):<22} | {fmt(h75):<22}")

    # ── verdict block ──
    print("\n" + "=" * 78)
    print("VERDICT")
    print("=" * 78)
    rd = next(s for s in overall if s["strategy"] == "rule_default")
    rov = next(s for s in overall if s["strategy"] == "rule_overridden")
    h75 = next(s for s in overall if s["strategy"] == "hybrid_75")
    h75o = next(s for s in overall if s["strategy"] == "hybrid_75_override")

    def line(name, s):
        if s["n_trades"] == 0:
            print(f"  {name:<26}: no trades")
            return
        print(f"  {name:<26}: n={s['n_trades']:>4}  WR={s['wr_pct']:5.1f}%  "
              f"mean={s['mean_bps']:+6.1f}bps  cum={s['sum_pct']:+6.2f}%")

    line("rule_default (live th=50)", rd)
    line("rule_overridden (current)", rov)
    line("hybrid_75 (proposed veto)", h75)
    line("hybrid_75 + overrides", h75o)

    # Recommendation logic (use DEDUPED stats; edge = positive expected value)
    print("")
    msg = []
    if h75["n_trades"] < 8:
        msg.append(f"⏳ Need more shadow data — hybrid_75 has only {h75['n_trades']} deduped trades. Wait 2-3 more days.")
    else:
        # Edge = positive mean_bps with WR >= 45 (asymmetric winners allowed),
        # OR WR > 55% with mean_bps > 0.
        has_edge = (h75["mean_bps"] > 5 and h75["wr_pct"] >= 45) or \
                   (h75["wr_pct"] > 55 and h75["mean_bps"] > 0)
        if has_edge:
            msg.append(f"✅ hybrid_75 shows edge: WR={h75['wr_pct']:.0f}% mean={h75['mean_bps']:+.1f}bps on n={h75['n_trades']} deduped trades.")
            if rd["n_trades"] > 0 and h75["mean_bps"] > rd["mean_bps"] + 3:
                msg.append("✅ hybrid_75 BEATS rule_default by >3 bps → safe to enable ML_VETO.")
            else:
                msg.append("⚠ hybrid_75 ≈ rule_default — ML veto may not improve P&L meaningfully.")
        else:
            msg.append("❌ hybrid_75 does not show edge in deduped window. Hold; consider retraining.")
        if h75["n_trades"] < 20:
            msg.append(f"⚠ Small sample (n={h75['n_trades']}). Re-run after 5+ more days to confirm.")

    for m in msg:
        print(f"  {m}")
    print("")


if __name__ == "__main__":
    main()
