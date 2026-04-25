#!/usr/bin/env python3
"""Backtest RSI-only strategy on historical Hyperliquid candles.

- Fetches candles from Hyperliquid candleSnapshot API.
- RSI <= 30 → LONG, RSI >= 70 → SHORT (same as live bot).
- ATR-based TP/SL (same multipliers as live: ATR_SL_MULT, ATR_TP_MULT).
- One position per coin at a time.
- Conservative: if TP and SL both touched in same candle, assume SL hit first.
- Entry at next candle's open after signal on closed candle.
- Simulates flat 20% margin per trade with max leverage per coin.

Usage:
  python tools/backtest_rsi.py --interval 1h --days 90
  python tools/backtest_rsi.py --interval 3m --days 30
  python tools/backtest_rsi.py --interval 15m --days 60 --coins BTC,ETH
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd
import requests

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from config import Config


# ── Indicators (same SMA-based RSI/ATR as live bot) ──────────────────────────

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI (matches TradingView / industry standard)."""
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat([
        (high - low).abs(),
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(window=period).mean()


# ── Hyperliquid candle fetching ──────────────────────────────────────────────

def _interval_ms(interval: str) -> int:
    s = (interval or "").strip().lower()
    if s.endswith("m"):
        return int(s[:-1]) * 60_000
    if s.endswith("h"):
        return int(s[:-1]) * 3_600_000
    if s.endswith("d"):
        return int(s[:-1]) * 86_400_000
    raise ValueError(f"Unsupported interval: {interval}")


def fetch_candles(
    session: requests.Session,
    coin: str,
    interval: str,
    start_ms: int,
    end_ms: int,
) -> pd.DataFrame:
    ms = _interval_ms(interval)
    limit = 500
    step = limit * ms
    overlap = 2 * ms
    rows: list[dict[str, Any]] = []
    cur = int(start_ms)
    while cur < end_ms:
        nxt = min(end_ms, cur + step)
        payload = {
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval, "startTime": cur, "endTime": nxt},
        }
        resp = session.post(Config.INFO_URL, json=payload, timeout=12)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            for c in data:
                if not isinstance(c, dict):
                    continue
                try:
                    rows.append({
                        "timestamp": int(c["t"]),
                        "open": float(c["o"]),
                        "high": float(c["h"]),
                        "low": float(c["l"]),
                        "close": float(c["c"]),
                        "volume": float(c["v"]),
                    })
                except Exception:
                    continue
        cur = max(cur + step - overlap, cur + ms)
        time.sleep(0.05)

    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    if df.empty:
        return df
    df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    df = df[(df["timestamp"] >= start_ms) & (df["timestamp"] <= end_ms)].reset_index(drop=True)
    return df


# ── Simulation ───────────────────────────────────────────────────────────────

@dataclass
class SimPos:
    side: str
    entry_i: int
    entry_ts: int
    entry_px: float
    tp_px: float
    sl_px: float
    atr: float
    rsi: float
    margin: float = 0.0
    size: float = 0.0
    leverage: int = 1


def simulate_coin(
    coin: str,
    df: pd.DataFrame,
    *,
    rsi_long: float,
    rsi_short: float,
    rsi_period: int,
    atr_period: int,
    atr_sl_mult: float,
    atr_tp_mult: float,
    sl_cooldown_candles: int = 0,
    margin_pct: float = 0.20,
    leverage: int = 20,
    starting_equity: float = 500.0,
) -> tuple[list[dict[str, Any]], float]:
    """Simulate trades for one coin. Returns (trades, final_equity)."""
    if df is None or df.empty or len(df) < rsi_period + 10:
        return [], starting_equity

    close = df["close"].astype(float)
    rsi_s = rsi(close, rsi_period)
    atr_s = atr(df, atr_period)

    trades: list[dict[str, Any]] = []
    pos: SimPos | None = None
    equity = float(starting_equity)
    cooldown_until_i = 0
    warmup = max(rsi_period, atr_period) + 5

    for i in range(warmup, len(df) - 1):
        # Candle i is closed; entry at candle i+1 open

        # ── Exit check for open position ──
        if pos is not None:
            j = i + 1
            if j < pos.entry_i:
                continue
            hi = float(df.iloc[j]["high"])
            lo = float(df.iloc[j]["low"])
            exit_reason = None
            exit_px = None

            if pos.side == "long":
                hit_sl = lo <= pos.sl_px
                hit_tp = hi >= pos.tp_px
                if hit_sl and hit_tp:
                    exit_reason = "sl"  # conservative
                    exit_px = pos.sl_px
                elif hit_sl:
                    exit_reason = "sl"
                    exit_px = pos.sl_px
                elif hit_tp:
                    exit_reason = "tp"
                    exit_px = pos.tp_px
            else:
                hit_sl = hi >= pos.sl_px
                hit_tp = lo <= pos.tp_px
                if hit_sl and hit_tp:
                    exit_reason = "sl"
                    exit_px = pos.sl_px
                elif hit_sl:
                    exit_reason = "sl"
                    exit_px = pos.sl_px
                elif hit_tp:
                    exit_reason = "tp"
                    exit_px = pos.tp_px

            if exit_reason:
                if pos.side == "long":
                    pnl_pct = (exit_px - pos.entry_px) / pos.entry_px
                else:
                    pnl_pct = (pos.entry_px - exit_px) / pos.entry_px

                pnl_usd = pos.size * abs(exit_px - pos.entry_px)
                if (pos.side == "long" and exit_px < pos.entry_px) or \
                   (pos.side == "short" and exit_px > pos.entry_px):
                    pnl_usd = -pnl_usd

                equity += pnl_usd

                trades.append({
                    "coin": coin,
                    "side": pos.side,
                    "opened_at": datetime.fromtimestamp(pos.entry_ts / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                    "closed_at": datetime.fromtimestamp(int(df.iloc[j]["timestamp"]) / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                    "entry_price": pos.entry_px,
                    "exit_price": exit_px,
                    "tp_price": pos.tp_px,
                    "sl_price": pos.sl_px,
                    "exit_reason": exit_reason,
                    "pnl_pct": round(pnl_pct * 100, 4),
                    "pnl_usd": round(pnl_usd, 2),
                    "equity_after": round(equity, 2),
                    "rsi_at_entry": pos.rsi,
                    "atr_at_entry": pos.atr,
                    "leverage": pos.leverage,
                    "margin": round(pos.margin, 2),
                    "size": pos.size,
                })

                if exit_reason == "sl" and sl_cooldown_candles > 0:
                    cooldown_until_i = j + sl_cooldown_candles

                pos = None
            continue

        # ── Entry signal on closed candle i ──
        if i < cooldown_until_i:
            continue

        rsi_val = float(rsi_s.iloc[i])
        atr_val = float(atr_s.iloc[i])
        if np.isnan(rsi_val) or np.isnan(atr_val) or atr_val <= 0:
            continue

        side = None
        if rsi_val <= rsi_long:
            side = "long"
        elif rsi_val >= rsi_short:
            side = "short"
        if not side:
            continue

        # Entry at next candle open
        entry_ts = int(df.iloc[i + 1]["timestamp"])
        entry_px = float(df.iloc[i + 1]["open"])

        sl_dist = atr_val * atr_sl_mult
        tp_dist = atr_val * atr_tp_mult
        if side == "long":
            tp_px = entry_px + tp_dist
            sl_px = entry_px - sl_dist
        else:
            tp_px = entry_px - tp_dist
            sl_px = entry_px + sl_dist

        # Position sizing: flat % of equity * leverage
        margin = equity * margin_pct
        if margin < 5.0:
            continue
        notional = margin * leverage
        size = notional / entry_px

        pos = SimPos(
            side=side,
            entry_i=i + 1,
            entry_ts=entry_ts,
            entry_px=entry_px,
            tp_px=tp_px,
            sl_px=sl_px,
            atr=atr_val,
            rsi=rsi_val,
            margin=margin,
            size=size,
            leverage=leverage,
        )

    # Close any remaining open position at last close
    if pos is not None:
        last_px = float(df.iloc[-1]["close"])
        if pos.side == "long":
            pnl_pct = (last_px - pos.entry_px) / pos.entry_px
        else:
            pnl_pct = (pos.entry_px - last_px) / pos.entry_px
        pnl_usd = pos.size * abs(last_px - pos.entry_px)
        if (pos.side == "long" and last_px < pos.entry_px) or \
           (pos.side == "short" and last_px > pos.entry_px):
            pnl_usd = -pnl_usd
        equity += pnl_usd
        trades.append({
            "coin": coin,
            "side": pos.side,
            "opened_at": datetime.fromtimestamp(pos.entry_ts / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "closed_at": datetime.fromtimestamp(int(df.iloc[-1]["timestamp"]) / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "entry_price": pos.entry_px,
            "exit_price": last_px,
            "tp_price": pos.tp_px,
            "sl_price": pos.sl_px,
            "exit_reason": "eod_close",
            "pnl_pct": round(pnl_pct * 100, 4),
            "pnl_usd": round(pnl_usd, 2),
            "equity_after": round(equity, 2),
            "rsi_at_entry": pos.rsi,
            "atr_at_entry": pos.atr,
            "leverage": pos.leverage,
            "margin": round(pos.margin, 2),
            "size": pos.size,
        })

    return trades, equity


# ── Report ───────────────────────────────────────────────────────────────────

def build_report(
    all_trades: list[dict[str, Any]],
    *,
    interval: str,
    days: int,
    coins: list[str],
    starting_equity: float,
) -> str:
    lines: list[str] = []
    lines.append(f"# RSI Backtest — {interval} candles, {days} days")
    lines.append("")
    lines.append(f"- **Coins**: {', '.join(coins)}")
    lines.append(f"- **Interval**: {interval}")
    lines.append(f"- **RSI**: long <= {Config.RSI_ENTRY_THRESHOLD}, short >= {Config.RSI_SHORT_THRESHOLD}, period={Config.RSI_PERIOD}")
    lines.append(f"- **ATR TP/SL**: SL={Config.ATR_SL_MULT}x, TP={Config.ATR_TP_MULT}x, period={Config.ATR_PERIOD}")
    lines.append(f"- **Starting equity**: ${starting_equity:.2f}")
    lines.append(f"- **Margin/trade**: 20%, leverage=20x")
    lines.append("")

    if not all_trades:
        lines.append("**No trades generated.**")
        return "\n".join(lines)

    wins = [t for t in all_trades if t["pnl_usd"] > 0]
    losses = [t for t in all_trades if t["pnl_usd"] < 0]
    flat = [t for t in all_trades if t["pnl_usd"] == 0]
    total_pnl = sum(t["pnl_usd"] for t in all_trades)
    final_eq = all_trades[-1].get("equity_after", starting_equity)
    max_eq = max(t.get("equity_after", 0) for t in all_trades)
    min_eq = min(t.get("equity_after", 0) for t in all_trades)
    longs = [t for t in all_trades if t["side"] == "long"]
    shorts = [t for t in all_trades if t["side"] == "short"]

    lines.append("## Summary")
    lines.append("")
    lines.append(f"| Metric | Value |")
    lines.append(f"|---|---|")
    lines.append(f"| Total trades | {len(all_trades)} |")
    lines.append(f"| Wins | {len(wins)} |")
    lines.append(f"| Losses | {len(losses)} |")
    lines.append(f"| Win rate | {len(wins)/len(all_trades)*100:.1f}% |")
    lines.append(f"| Total PnL | ${total_pnl:+.2f} |")
    lines.append(f"| Final equity | ${final_eq:.2f} |")
    lines.append(f"| Return | {(final_eq - starting_equity) / starting_equity * 100:+.1f}% |")
    lines.append(f"| Peak equity | ${max_eq:.2f} |")
    lines.append(f"| Trough equity | ${min_eq:.2f} |")
    lines.append(f"| Avg win | ${sum(t['pnl_usd'] for t in wins)/len(wins):.2f} |" if wins else "| Avg win | — |")
    lines.append(f"| Avg loss | ${sum(t['pnl_usd'] for t in losses)/len(losses):.2f} |" if losses else "| Avg loss | — |")
    lines.append(f"| Longs | {len(longs)} (win {sum(1 for t in longs if t['pnl_usd']>0)}) |")
    lines.append(f"| Shorts | {len(shorts)} (win {sum(1 for t in shorts if t['pnl_usd']>0)}) |")
    lines.append("")

    # Per-coin breakdown
    lines.append("## Per-coin breakdown")
    lines.append("")
    lines.append("| Coin | Trades | Wins | Losses | Win% | PnL |")
    lines.append("|---|---|---|---|---|---|")
    coin_groups: dict[str, list] = {}
    for t in all_trades:
        coin_groups.setdefault(t["coin"], []).append(t)
    for c in coins:
        ct = coin_groups.get(c, [])
        if not ct:
            continue
        cw = sum(1 for t in ct if t["pnl_usd"] > 0)
        cl = sum(1 for t in ct if t["pnl_usd"] < 0)
        cpnl = sum(t["pnl_usd"] for t in ct)
        lines.append(f"| {c} | {len(ct)} | {cw} | {cl} | {cw/len(ct)*100:.1f}% | ${cpnl:+.2f} |")
    lines.append("")

    # Biggest trades
    sorted_by_pnl = sorted(all_trades, key=lambda t: t["pnl_usd"])
    lines.append("## Top 5 wins")
    lines.append("")
    lines.append("| Coin | Side | Entry | Exit | PnL | RSI |")
    lines.append("|---|---|---|---|---|---|")
    for t in sorted_by_pnl[-5:][::-1]:
        lines.append(f"| {t['coin']} | {t['side']} | {t['entry_price']:.4f} | {t['exit_price']:.4f} | ${t['pnl_usd']:+.2f} | {t['rsi_at_entry']:.1f} |")
    lines.append("")

    lines.append("## Top 5 losses")
    lines.append("")
    lines.append("| Coin | Side | Entry | Exit | PnL | RSI |")
    lines.append("|---|---|---|---|---|---|")
    for t in sorted_by_pnl[:5]:
        lines.append(f"| {t['coin']} | {t['side']} | {t['entry_price']:.4f} | {t['exit_price']:.4f} | ${t['pnl_usd']:+.2f} | {t['rsi_at_entry']:.1f} |")
    lines.append("")

    return "\n".join(lines)


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="RSI-only backtest on Hyperliquid candles")
    ap.add_argument("--interval", type=str, default="1h", help="Candle interval (e.g. 1h, 3m, 15m)")
    ap.add_argument("--days", type=int, default=90, help="Lookback days")
    ap.add_argument("--coins", type=str, default="", help="Comma-separated coins (default: from .env)")
    ap.add_argument("--equity", type=float, default=500.0, help="Starting equity ($)")
    ap.add_argument("--leverage", type=int, default=20, help="Leverage per trade")
    args = ap.parse_args()

    coins = [c.strip() for c in args.coins.split(",") if c.strip()] if args.coins else list(Config.COINS)
    interval = args.interval.strip()

    print(f"RSI backtest: {interval} candles, {args.days} days, coins={coins}")
    print(f"  RSI: long<={Config.RSI_ENTRY_THRESHOLD} short>={Config.RSI_SHORT_THRESHOLD} period={Config.RSI_PERIOD}")
    print(f"  ATR: SL={Config.ATR_SL_MULT}x TP={Config.ATR_TP_MULT}x period={Config.ATR_PERIOD}")
    print(f"  Equity: ${args.equity} | Margin: 20% | Leverage: {args.leverage}x")
    print()

    now_ms = int(time.time() * 1000)
    ims = _interval_ms(interval)
    end_ms = (now_ms // ims) * ims  # last fully closed candle
    start_ms = end_ms - args.days * 86_400_000

    # SL cooldown in candle units
    sl_cooldown_candles = 0
    if Config.SL_COOLDOWN_MINUTES > 0:
        candle_minutes = ims / 60_000
        sl_cooldown_candles = max(1, int(Config.SL_COOLDOWN_MINUTES / candle_minutes))

    session = requests.Session()
    all_trades: list[dict[str, Any]] = []
    equity = float(args.equity)

    for idx, coin in enumerate(coins, 1):
        print(f"[{idx}/{len(coins)}] Fetching {coin} {interval} candles...")
        df = fetch_candles(session, coin, interval, start_ms, end_ms)
        print(f"  {coin}: {len(df)} candles ({interval})")
        if df.empty:
            continue

        trades, eq_after = simulate_coin(
            coin, df,
            rsi_long=float(Config.RSI_ENTRY_THRESHOLD),
            rsi_short=float(Config.RSI_SHORT_THRESHOLD),
            rsi_period=int(Config.RSI_PERIOD),
            atr_period=int(Config.ATR_PERIOD),
            atr_sl_mult=float(Config.ATR_SL_MULT),
            atr_tp_mult=float(Config.ATR_TP_MULT),
            sl_cooldown_candles=sl_cooldown_candles,
            margin_pct=0.20,
            leverage=args.leverage,
            starting_equity=equity,
        )
        equity = eq_after
        w = sum(1 for t in trades if t["pnl_usd"] > 0)
        l = sum(1 for t in trades if t["pnl_usd"] < 0)
        pnl = sum(t["pnl_usd"] for t in trades)
        print(f"  {coin}: {len(trades)} trades, W={w} L={l}, PnL=${pnl:+.2f}, equity=${equity:.2f}")
        all_trades.extend(trades)

    print()
    if not all_trades:
        print("No trades generated.")
        return 0

    total_pnl = sum(t["pnl_usd"] for t in all_trades)
    total_w = sum(1 for t in all_trades if t["pnl_usd"] > 0)
    print(f"TOTAL: {len(all_trades)} trades, {total_w} wins, WR={total_w/len(all_trades)*100:.1f}%, PnL=${total_pnl:+.2f}, equity=${equity:.2f}")

    # Write outputs
    out_dir = str(getattr(Config, "LIVE_LOG_DIR", "live_logs"))
    os.makedirs(out_dir, exist_ok=True)
    tag = f"rsi_{interval}_{args.days}d"

    trades_path = os.path.join(out_dir, f"backtest_{tag}_trades.json")
    report_path = os.path.join(out_dir, f"backtest_{tag}_report.md")

    with open(trades_path, "w", encoding="utf-8") as f:
        json.dump(all_trades, f, indent=2)

    report = build_report(all_trades, interval=interval, days=args.days, coins=coins, starting_equity=float(args.equity))
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)

    print(f"\nWROTE {trades_path}")
    print(f"WROTE {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
