"""
MFE (max favorable excursion) study on closed live trades.

Question: Of the trades that ended as losses, how many were first in profit
by >= 1.0 / 1.5 / 2.0 / 2.5 / 3.0 x ATR_at_entry before reversing?

If a high % of losers had MFE >= ~1.5 ATR, a breakeven-stop or partial-take
rule has real expected value. If the % is low, the symptom is just variance.

Pulls fills from the exchange, pairs them into round-trip trades (FIFO),
then computes MFE using 1H candles from the Postgres warehouse.

Read-only. No trading side effects.
"""
from __future__ import annotations
import logging
import time
from datetime import datetime, timezone
from collections import defaultdict, deque

import pandas as pd

from config import Config
from live_execution import LiveExecutor
from warehouse.db import connect
from warehouse.reader import load_candles


WF_START = datetime(2026, 4, 19, 0, 0, tzinfo=timezone.utc)
ATR_PERIOD = 14
MFE_BUCKETS = [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]


def wilder_atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    # Wilder's smoothing == EMA with alpha=1/period
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def pair_trades(fills: list[dict]) -> list[dict]:
    """FIFO pair entries and exits per coin. Returns one record per round-trip."""
    fills = sorted(fills, key=lambda f: int(f.get("time", 0)))
    open_lots: dict[str, deque] = defaultdict(deque)  # coin -> [(side, sz, px, t)]
    trades: list[dict] = []

    def is_buy(f) -> bool:
        # HL "side": "B" buy, "A" sell
        s = str(f.get("side", "")).upper()
        return s in ("B", "BUY")

    for f in fills:
        coin = f.get("coin", "?")
        sz = float(f.get("sz", 0) or 0)
        px = float(f.get("px", 0) or 0)
        t = int(f.get("time", 0) or 0)
        pnl = float(f.get("closedPnl", 0) or 0)
        fee = float(f.get("fee", 0) or 0)
        buy = is_buy(f)
        lots = open_lots[coin]

        # Determine if this fill OPENS or CLOSES.
        # If existing lots are same direction -> open. Opposite -> close.
        if not lots:
            lots.append({"long": buy, "sz": sz, "px": px, "t": t})
            continue
        head = lots[0]
        same_dir = head["long"] == buy
        if same_dir:
            lots.append({"long": buy, "sz": sz, "px": px, "t": t})
            continue

        # Closing fill - consume lots FIFO
        remaining = sz
        while remaining > 1e-12 and lots:
            lot = lots[0]
            take = min(lot["sz"], remaining)
            # exit price = px, entry price = lot["px"]
            entry_px = lot["px"]
            entry_t = lot["t"]
            exit_px = px
            exit_t = t
            long = lot["long"]
            tr_pnl = (exit_px - entry_px) * take if long else (entry_px - exit_px) * take
            trades.append({
                "coin": coin,
                "long": long,
                "sz": take,
                "entry_px": entry_px,
                "exit_px": exit_px,
                "entry_t": entry_t,
                "exit_t": exit_t,
                "pnl": tr_pnl,
                # we lose per-lot fee/closedPnl granularity; track exit pnl proportionally
                "exit_pnl_share": pnl * (take / sz) if sz > 0 else 0.0,
                "exit_fee_share": fee * (take / sz) if sz > 0 else 0.0,
            })
            lot["sz"] -= take
            remaining -= take
            if lot["sz"] <= 1e-12:
                lots.popleft()

        if remaining > 1e-12:
            # Closing fill larger than open inventory -> position flipped.
            lots.append({"long": buy, "sz": remaining, "px": px, "t": t})

    return trades


def compute_atr_and_mfe(trade: dict, candles: pd.DataFrame) -> dict:
    """For a paired trade, compute ATR_at_entry and MFE in ATR units."""
    if candles.empty:
        return {**trade, "atr_entry": None, "mfe_price": None, "mfe_atr": None}

    df = candles.sort_values("timestamp").reset_index(drop=True)
    df["atr"] = wilder_atr(df, ATR_PERIOD)

    # ATR at entry = ATR of bar whose ts <= entry_t (i.e. last closed bar before entry)
    entry_t = trade["entry_t"]
    exit_t = trade["exit_t"]
    pre = df[df["timestamp"] <= entry_t]
    if pre.empty or pd.isna(pre["atr"].iloc[-1]):
        return {**trade, "atr_entry": None, "mfe_price": None, "mfe_atr": None}
    atr_entry = float(pre["atr"].iloc[-1])

    # In-trade bars: ts in [entry_t, exit_t]. Use full bar high/low.
    in_trade = df[(df["timestamp"] >= entry_t) & (df["timestamp"] <= exit_t)]
    if in_trade.empty:
        return {**trade, "atr_entry": atr_entry, "mfe_price": 0.0, "mfe_atr": 0.0}

    entry_px = trade["entry_px"]
    if trade["long"]:
        peak = float(in_trade["high"].max())
        mfe_price = peak - entry_px
    else:
        trough = float(in_trade["low"].min())
        mfe_price = entry_px - trough
    mfe_atr = mfe_price / atr_entry if atr_entry > 0 else None
    return {**trade, "atr_entry": atr_entry, "mfe_price": mfe_price, "mfe_atr": mfe_atr}


def main():
    logging.basicConfig(level=logging.WARNING)
    logger = logging.getLogger("mfe")
    le = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
    le.preflight(logger)

    start_ms = int(WF_START.timestamp() * 1000)
    now_ms = int(time.time() * 1000)
    print(f"Pulling fills {WF_START.isoformat()} -> now ...")
    fills = le.fetch_fills_by_time(start_time_ms=start_ms, end_time_ms=now_ms,
                                   aggregate_by_time=False)
    print(f"raw fills: {len(fills)}")

    trades = pair_trades(fills)
    print(f"paired round-trip trades: {len(trades)}")
    if not trades:
        print("Nothing to analyse.")
        return

    # group by coin so we can fetch candles once
    by_coin: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        by_coin[t["coin"]].append(t)

    enriched: list[dict] = []
    with connect() as conn:
        for coin, tr_list in by_coin.items():
            min_t = min(t["entry_t"] for t in tr_list)
            max_t = max(t["exit_t"] for t in tr_list)
            # pad start by 30 bars (ATR warm-up) and end by 1 bar
            pad_ms = 30 * 60 * 60 * 1000
            candles = load_candles(conn, "candles_1h", coin,
                                   start_ms=min_t - pad_ms,
                                   end_ms=max_t + 60 * 60 * 1000)
            if candles.empty:
                print(f"  WARN no warehouse candles for {coin}, skipping {len(tr_list)} trades")
                continue
            for t in tr_list:
                enriched.append(compute_atr_and_mfe(t, candles))

    # Filter to those with valid MFE
    usable = [t for t in enriched if t.get("mfe_atr") is not None]
    print(f"trades with usable ATR/MFE: {len(usable)} / {len(enriched)}")

    losers = [t for t in usable if t["pnl"] < 0]
    winners = [t for t in usable if t["pnl"] > 0]
    print(f"\nWinners: {len(winners)}   Losers: {len(losers)}")

    if losers:
        print("\n=== MFE distribution of LOSING trades ===")
        print(f"{'bucket':<14}{'count':>8}{'pct_of_losers':>16}")
        for b in MFE_BUCKETS:
            n = sum(1 for t in losers if t["mfe_atr"] >= b)
            pct = n / len(losers) * 100
            print(f"  MFE >= {b:.1f} ATR{'':<3}{n:>8}{pct:>15.1f}%")
        avg_mfe_loser = sum(t["mfe_atr"] for t in losers) / len(losers)
        med_mfe_loser = sorted(t["mfe_atr"] for t in losers)[len(losers) // 2]
        print(f"\n  avg MFE on losers: {avg_mfe_loser:.2f} ATR")
        print(f"  median MFE on losers: {med_mfe_loser:.2f} ATR")

    if winners:
        print("\n=== MFE distribution of WINNING trades (sanity check) ===")
        print(f"{'bucket':<14}{'count':>8}{'pct_of_winners':>16}")
        for b in MFE_BUCKETS:
            n = sum(1 for t in winners if t["mfe_atr"] >= b)
            pct = n / len(winners) * 100
            print(f"  MFE >= {b:.1f} ATR{'':<3}{n:>8}{pct:>15.1f}%")
        avg_mfe_winner = sum(t["mfe_atr"] for t in winners) / len(winners)
        print(f"\n  avg MFE on winners: {avg_mfe_winner:.2f} ATR")

    # ===== Counter-factual P&L: what would BE-stop @ +k ATR have done? =====
    # Rule: if MFE >= k*ATR at any point, the SL gets moved to entry.
    #   - If trade ended as a loser: assume it would have exited at BE (pnl = 0 instead of pnl<0).
    #   - If trade ended as a winner: pnl unchanged (MFE >= k means it was in profit;
    #     BE stop only triggers a flat exit if it then reverses, which by definition means
    #     it would have been a loser without BE -> already handled above).
    # This is an OPTIMISTIC bound (real BE stops can be slipped, can also stop-out winners
    # that briefly tag entry then run). Use as a sanity check, not as truth.
    print("\n=== Counter-factual: breakeven stop after +k*ATR ===")
    base_pnl = sum(t["pnl"] for t in usable)
    print(f"baseline pnl over {len(usable)} usable trades: {base_pnl:+.4f} USD")
    print(f"{'k (ATR)':<10}{'losers_saved':>14}{'pnl_recovered':>16}{'new_total':>14}")
    for k in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]:
        saved = [t for t in losers if t["mfe_atr"] >= k]
        recovered = -sum(t["pnl"] for t in saved)  # losers' pnl is negative
        new_total = base_pnl + recovered
        print(f"  {k:<10.1f}{len(saved):>14}{recovered:>+16.4f}{new_total:>+14.4f}")

    # ===== Counter-factual: tighter TP @ k*ATR =====
    # If MFE >= k_tp at any point, the trade would have hit TP.
    # We don't know exact entry sl distance per trade so use sl = 1.75 * ATR_entry (live setting).
    # New pnl = +k_tp * ATR_entry * sz   (if MFE >= k_tp)
    # Else trade ran to its actual outcome (pnl unchanged). This is also an OPTIMISTIC bound
    # (assumes price reaches TP cleanly without prior SL hit, which we can't verify intrabar).
    print("\n=== Counter-factual: tighter fixed TP at k_tp * ATR (current is 4.0) ===")
    print(f"{'k_tp':<8}{'tp_hit':>8}{'tp_hit%':>9}{'pnl_delta':>14}{'new_total':>14}")
    for k_tp in [2.0, 2.5, 3.0, 3.5, 4.0]:
        new_pnl = 0.0
        hits = 0
        for t in usable:
            if t["mfe_atr"] >= k_tp:
                # trade would have hit tighter TP
                tp_pnl = k_tp * t["atr_entry"] * t["sz"]
                new_pnl += tp_pnl
                hits += 1
            else:
                new_pnl += t["pnl"]
        delta = new_pnl - base_pnl
        pct = hits / len(usable) * 100
        print(f"  {k_tp:<8.1f}{hits:>8}{pct:>8.1f}%{delta:>+14.4f}{new_pnl:>+14.4f}")


if __name__ == "__main__":
    main()
