"""Realistic paper-trade simulator for ML primary signals.

Reads `live_logs/ml_shadow.jsonl`, replays each high-confidence ML signal as
a paper trade with proper TP/SL/cooldown/fees against 1h warehouse candles,
and outputs honest P&L figures.

Unlike `analyze_shadow.py` (which uses naive fixed-horizon fwd return),
this simulator hits TP or SL based on bar high/low, respects cooldowns to
prevent overlapping positions per coin, and deducts taker fees both sides.

Usage:
    python -m ml.ml_primary_shadow                          # defaults
    python -m ml.ml_primary_shadow --coins ENA,TAO,ETH      # allowlist
    python -m ml.ml_primary_shadow --score-th 75 --tp-mult 1.5 --sl-mult 1.0
    python -m ml.ml_primary_shadow --equity 535 --risk-pct 1.0 --leverage 5
    python -m ml.ml_primary_shadow --since-days 5
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from warehouse import db, reader

LOG_PATH = Path(__file__).resolve().parent.parent / "live_logs" / "ml_shadow.jsonl"
DEFAULT_ALLOWLIST = ["ENA", "TAO", "ETH", "HYPE"]


def _load_records(path: Path, since_ms: Optional[int]) -> pd.DataFrame:
    rows = []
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


def _atr_from_candles(candles: pd.DataFrame, end_ts: int, period: int = 14) -> Optional[float]:
    """Compute ATR-14 over the `period` 1h bars ending at end_ts (exclusive)."""
    window = candles[candles["timestamp"] < end_ts].tail(period + 1)
    if len(window) < period:
        return None
    h, l, c = window["high"].values, window["low"].values, window["close"].values
    tr = np.maximum.reduce([
        h[1:] - l[1:],
        np.abs(h[1:] - c[:-1]),
        np.abs(l[1:] - c[:-1]),
    ])
    return float(tr.mean())


def _simulate_trade(
    candles: pd.DataFrame,
    entry_ts: int,
    side: str,          # "long" or "short"
    tp_mult: float,
    sl_mult: float,
    max_hold_h: int,
) -> Optional[dict]:
    """Walk forward from entry_ts; return trade dict with exit info, or None."""
    entry_row = candles[candles["timestamp"] == entry_ts]
    if entry_row.empty:
        return None
    entry_price = float(entry_row["close"].iloc[0])
    atr = _atr_from_candles(candles, entry_ts, period=14)
    if atr is None or atr <= 0:
        return None

    sign = 1.0 if side == "long" else -1.0
    tp_price = entry_price + sign * tp_mult * atr
    sl_price = entry_price - sign * sl_mult * atr

    future = candles[(candles["timestamp"] > entry_ts) &
                     (candles["timestamp"] <= entry_ts + max_hold_h * 3_600_000)]
    if future.empty:
        return None

    exit_price = None
    exit_ts = None
    exit_reason = None
    for _, bar in future.iterrows():
        bh, bl = float(bar["high"]), float(bar["low"])
        tp_hit = (side == "long" and bh >= tp_price) or (side == "short" and bl <= tp_price)
        sl_hit = (side == "long" and bl <= sl_price) or (side == "short" and bh >= sl_price)
        if tp_hit and sl_hit:
            # Conservative: assume SL hit first when both touched in same bar
            exit_price, exit_reason = sl_price, "sl_conflict"
        elif tp_hit:
            exit_price, exit_reason = tp_price, "tp"
        elif sl_hit:
            exit_price, exit_reason = sl_price, "sl"
        if exit_price is not None:
            exit_ts = int(bar["timestamp"])
            break

    if exit_price is None:
        last = future.iloc[-1]
        exit_price = float(last["close"])
        exit_ts = int(last["timestamp"])
        exit_reason = "timeout"

    gross_ret = sign * (exit_price - entry_price) / entry_price
    return {
        "entry_ts": entry_ts,
        "entry_price": entry_price,
        "exit_ts": exit_ts,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        "side": side,
        "atr": atr,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "gross_ret": gross_ret,
        "hold_hours": (exit_ts - entry_ts) // 3_600_000,
    }


def _print_table(title: str, rows: list[dict], cols: list[tuple[str, str]]):
    print("\n" + "=" * 92)
    print(title)
    print("=" * 92)
    header = "  " + "  ".join(f"{c[1]:>10}" if i > 0 else f"{c[1]:<12}"
                              for i, c in enumerate(cols))
    print(header)
    print("  " + "  ".join("-" * (12 if i == 0 else 10) for i, _ in enumerate(cols)))
    for r in rows:
        line = "  "
        for i, (k, _) in enumerate(cols):
            v = r.get(k, "")
            if isinstance(v, float):
                cell = f"{v:>+10.2f}" if i > 0 else f"{v:<12.2f}"
            elif isinstance(v, int):
                cell = f"{v:>10d}" if i > 0 else f"{v:<12d}"
            else:
                cell = f"{str(v):>10}" if i > 0 else f"{str(v):<12}"
            line += cell + "  "
        print(line)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=str(LOG_PATH))
    ap.add_argument("--since-days", type=float, default=None)
    ap.add_argument("--coins", default=",".join(DEFAULT_ALLOWLIST),
                    help=f"comma-separated allowlist (default: {','.join(DEFAULT_ALLOWLIST)})")
    ap.add_argument("--score-th", type=float, default=75.0)
    ap.add_argument("--tp-mult", type=float, default=1.5, help="TP = entry + side * mult * ATR")
    ap.add_argument("--sl-mult", type=float, default=1.0, help="SL = entry - side * mult * ATR")
    ap.add_argument("--max-hold-h", type=int, default=4)
    ap.add_argument("--cooldown-h", type=int, default=4, help="hours after exit before same coin can re-enter")
    ap.add_argument("--fee-bps", type=float, default=4.5, help="one-way taker fee in bps (HL = 4.5)")
    ap.add_argument("--equity", type=float, default=535.0)
    ap.add_argument("--risk-pct", type=float, default=1.0, help="risk per trade as %% of equity")
    ap.add_argument("--leverage", type=int, default=5)
    ap.add_argument("--export-trades", default=None, help="optional JSONL output of all trades")
    args = ap.parse_args()

    allowlist = [c.strip() for c in args.coins.split(",") if c.strip()]
    since_ms = None
    if args.since_days:
        since_ms = int((pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=args.since_days)).timestamp() * 1000)

    df = _load_records(Path(args.log), since_ms)
    print(f"loaded {len(df)} shadow records; {df['coin'].nunique()} coins")
    print(f"allowlist: {allowlist}")
    print(f"params: score>={args.score_th}, TP={args.tp_mult}xATR, SL={args.sl_mult}xATR, "
          f"max_hold={args.max_hold_h}h, cooldown={args.cooldown_h}h, fee={args.fee_bps}bps/side")
    print(f"sizing: equity=${args.equity:.2f}, risk={args.risk_pct}%, max_lev={args.leverage}x\n")

    # Filter signals
    df = df[df["coin"].isin(allowlist)].copy()
    df["ml_score"] = df["ml_score"].astype(float)
    df["ml_side"] = df["ml_side"].fillna("").str.lower()
    df = df[(df["ml_score"].abs() >= args.score_th) & df["ml_side"].isin(["long", "short"])]
    df = df.sort_values("candle_ts")

    if df.empty:
        print("no signals passed the threshold.")
        return

    # Preload candles per coin
    candle_cache: dict[str, pd.DataFrame] = {}
    with db.connect() as conn:
        for coin in allowlist:
            c = reader.load_candles(conn, "candles_1h", coin)
            if not c.empty:
                c = c.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
            candle_cache[coin] = c

    # Replay signals with cooldown enforcement
    cooldown_ms = args.cooldown_h * 3_600_000
    next_allowed: dict[str, int] = {}
    trades: list[dict] = []
    skipped_cooldown = 0
    skipped_nocandle = 0

    for _, sig in df.iterrows():
        coin = sig["coin"]
        ts = int(sig["candle_ts"])
        if ts < next_allowed.get(coin, 0):
            skipped_cooldown += 1
            continue
        candles = candle_cache.get(coin, pd.DataFrame())
        if candles.empty:
            skipped_nocandle += 1
            continue
        tr = _simulate_trade(candles, ts, sig["ml_side"], args.tp_mult, args.sl_mult, args.max_hold_h)
        if tr is None:
            skipped_nocandle += 1
            continue

        # Position sizing: risk_$ / sl_distance_pct = notional, capped by leverage
        sl_distance_pct = abs(tr["sl_price"] - tr["entry_price"]) / tr["entry_price"]
        risk_dollars = args.equity * (args.risk_pct / 100.0)
        notional = risk_dollars / sl_distance_pct if sl_distance_pct > 0 else 0.0
        max_notional = args.equity * args.leverage
        notional = min(notional, max_notional)

        gross_pnl_usd = notional * tr["gross_ret"]
        fee_usd = notional * (args.fee_bps / 10_000.0) * 2  # round trip
        net_pnl_usd = gross_pnl_usd - fee_usd

        tr.update({
            "coin": coin,
            "ml_score": float(sig["ml_score"]),
            "notional_usd": notional,
            "gross_pnl_usd": gross_pnl_usd,
            "fee_usd": fee_usd,
            "net_pnl_usd": net_pnl_usd,
            "net_pnl_bps": net_pnl_usd / notional * 10_000 if notional > 0 else 0,
        })
        trades.append(tr)
        next_allowed[coin] = int(tr["exit_ts"]) + cooldown_ms

    if not trades:
        print(f"no trades simulated (skipped: cooldown={skipped_cooldown}, no_candle={skipped_nocandle})")
        return

    tdf = pd.DataFrame(trades)
    print(f"simulated {len(tdf)} trades (skipped: cooldown={skipped_cooldown}, no_candle={skipped_nocandle})\n")

    # ── Per-coin summary ──
    per_coin = []
    for coin, sub in tdf.groupby("coin"):
        per_coin.append({
            "coin": coin,
            "n": int(len(sub)),
            "wr_pct": float((sub["net_pnl_usd"] > 0).mean() * 100),
            "gross_$": float(sub["gross_pnl_usd"].sum()),
            "fees_$": float(sub["fee_usd"].sum()),
            "net_$": float(sub["net_pnl_usd"].sum()),
            "avg_bps": float(sub["net_pnl_bps"].mean()),
            "avg_hold_h": float(sub["hold_hours"].mean()),
        })
    per_coin.sort(key=lambda r: -r["net_$"])
    _print_table(
        "PER-COIN PAPER P&L",
        per_coin,
        [("coin", "coin"), ("n", "n"), ("wr_pct", "WR%"),
         ("gross_$", "gross $"), ("fees_$", "fees $"), ("net_$", "NET $"),
         ("avg_bps", "avg bps"), ("avg_hold_h", "hold h")],
    )

    # ── Exit-reason breakdown ──
    reasons = []
    for reason, sub in tdf.groupby("exit_reason"):
        reasons.append({
            "exit_reason": reason,
            "n": int(len(sub)),
            "pct": float(len(sub) / len(tdf) * 100),
            "net_$": float(sub["net_pnl_usd"].sum()),
            "avg_bps": float(sub["net_pnl_bps"].mean()),
        })
    _print_table(
        "EXIT REASONS",
        reasons,
        [("exit_reason", "reason"), ("n", "n"), ("pct", "% trades"),
         ("net_$", "net $"), ("avg_bps", "avg bps")],
    )

    # ── Daily P&L curve ──
    tdf["exit_day"] = pd.to_datetime(tdf["exit_ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    daily = tdf.groupby("exit_day").agg(
        n=("net_pnl_usd", "size"),
        net_usd=("net_pnl_usd", "sum"),
    ).reset_index()
    daily["cum_usd"] = daily["net_usd"].cumsum()
    daily_rows = [{"day": r["exit_day"], "n": int(r["n"]),
                   "net_$": float(r["net_usd"]), "cum_$": float(r["cum_usd"])}
                  for _, r in daily.iterrows()]
    _print_table(
        "DAILY P&L",
        daily_rows,
        [("day", "day"), ("n", "n"), ("net_$", "net $"), ("cum_$", "cum $")],
    )

    # ── Bottom-line summary ──
    n = len(tdf)
    wr = float((tdf["net_pnl_usd"] > 0).mean() * 100)
    gross = float(tdf["gross_pnl_usd"].sum())
    fees = float(tdf["fee_usd"].sum())
    net = float(tdf["net_pnl_usd"].sum())
    days = max(1.0, (tdf["exit_ts"].max() - tdf["exit_ts"].min()) / (1000 * 86400))
    print("\n" + "=" * 92)
    print("SUMMARY")
    print("=" * 92)
    print(f"  trades       : {n}")
    print(f"  win rate     : {wr:.1f}%")
    print(f"  gross P&L    : ${gross:+.2f}")
    print(f"  fees paid    : ${fees:.2f}")
    print(f"  NET P&L      : ${net:+.2f}  ({net/args.equity*100:+.2f}% of equity)")
    print(f"  window       : {days:.1f} days")
    print(f"  daily avg    : ${net/days:+.2f}/day  ({net/days/args.equity*100:+.3f}%/day)")
    print(f"  avg trade    : ${net/n:+.3f}  ({tdf['net_pnl_bps'].mean():+.1f} bps)")
    print(f"  best trade   : ${tdf['net_pnl_usd'].max():+.2f}")
    print(f"  worst trade  : ${tdf['net_pnl_usd'].min():+.2f}")

    # Verdict
    print("")
    if n < 8:
        print(f"  ⏳ Only {n} trades — need more data. Re-run after 3-5 more days.")
    elif net <= 0:
        print(f"  ❌ Net negative after fees. Consider tighter score threshold or different TP/SL.")
    elif net > 0 and wr >= 50:
        print(f"  ✅ Positive net edge. If consistent over n>=20 trades → safe to deploy as ML_PRIMARY in live paper.")
    else:
        print(f"  ⚠ Marginal: net positive but WR<50. Edge depends on asymmetric winners. Verify with more data.")

    if args.export_trades:
        out = Path(args.export_trades)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            for tr in trades:
                f.write(json.dumps(tr, default=str) + "\n")
        print(f"\n  exported all trades → {out}")


if __name__ == "__main__":
    main()
