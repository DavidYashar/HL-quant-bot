"""One-off: pull on-exchange account state and recent fills since the 1H deploy restart.
Prints a plain text summary for analysis. No trading side effects.
"""
from __future__ import annotations
import os
import time
from datetime import datetime, timezone
from collections import defaultdict

from config import Config  # loads .env
from live_execution import LiveExecutor


def ts_to_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def main():
    import logging
    logger = logging.getLogger("analyze")
    logging.basicConfig(level=logging.WARNING)
    le = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
    le.preflight(logger)

    # account
    us = le.info.user_state(Config.ADDRESS)
    ms = us.get("marginSummary", {}) if isinstance(us, dict) else {}
    eq = float(ms.get("accountValue", 0) or 0)
    print(f"\naccount_equity_usd = {eq:.4f}")
    print(f"marginSummary: accountValue={ms.get('accountValue')}  totalMarginUsed={ms.get('totalMarginUsed')}  totalNtlPos={ms.get('totalNtlPos')}")

    # open positions
    positions = us.get("assetPositions", []) if isinstance(us, dict) else []
    print(f"\nOPEN POSITIONS ({len(positions)}):")
    for p in positions:
        pos = p.get("position", {})
        coin = pos.get("coin")
        szi = float(pos.get("szi", 0) or 0)
        entry_px = pos.get("entryPx")
        upnl = pos.get("unrealizedPnl")
        lev = pos.get("leverage", {}).get("value")
        print(f"  {coin:<8} szi={szi:>12.6f} entry={entry_px} uPnL={upnl} lev={lev}")

    # fills since Apr 19
    start_ms = int(datetime(2026, 4, 19, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    now_ms = int(time.time() * 1000)
    print(f"\nFetching fills {ts_to_str(start_ms)} -> {ts_to_str(now_ms)} ...")
    fills = le.fetch_fills_by_time(start_time_ms=start_ms, end_time_ms=now_ms, aggregate_by_time=False)
    print(f"raw fills returned: {len(fills)}")

    # realized trades = fills with nonzero closedPnl
    closed = [f for f in fills if abs(float(f.get("closedPnl", 0) or 0)) > 1e-9]
    print(f"closing fills: {len(closed)}")

    wins = [f for f in closed if float(f["closedPnl"]) > 0]
    losses = [f for f in closed if float(f["closedPnl"]) < 0]
    total_pnl = sum(float(f["closedPnl"]) for f in closed)
    total_fee = sum(float(f.get("fee", 0) or 0) for f in fills)

    print(f"\n=== PnL since launch ===")
    print(f"wins: {len(wins)}  losses: {len(losses)}  win_rate: {len(wins)/max(len(closed),1)*100:.1f}%")
    print(f"sum closedPnl: {total_pnl:+.4f} USD")
    print(f"sum fees     : {total_fee:+.4f} USD")
    print(f"net (pnl-fee): {total_pnl - abs(total_fee):+.4f} USD")
    if wins:
        avg_win = sum(float(f["closedPnl"]) for f in wins) / len(wins)
        print(f"avg win      : {avg_win:+.4f}")
    if losses:
        avg_loss = sum(float(f["closedPnl"]) for f in losses) / len(losses)
        print(f"avg loss     : {avg_loss:+.4f}")
    if wins and losses:
        gross_win = sum(float(f["closedPnl"]) for f in wins)
        gross_loss = -sum(float(f["closedPnl"]) for f in losses)
        pf = gross_win / gross_loss if gross_loss > 0 else float("inf")
        print(f"profit factor: {pf:.3f}")

    # per coin breakdown
    per_coin = defaultdict(lambda: {"wins": 0, "losses": 0, "pnl": 0.0, "trades": 0})
    for f in closed:
        c = f.get("coin", "?")
        p = float(f["closedPnl"])
        per_coin[c]["trades"] += 1
        per_coin[c]["pnl"] += p
        if p > 0:
            per_coin[c]["wins"] += 1
        elif p < 0:
            per_coin[c]["losses"] += 1

    print(f"\n=== Per-coin closed trades ===")
    print(f"{'coin':<8}{'trades':>7}{'W':>4}{'L':>4}{'pnl_usd':>12}{'wr%':>7}")
    for coin, d in sorted(per_coin.items(), key=lambda x: -abs(x[1]['pnl'])):
        tr = d['trades']
        w = d['wins']
        wr = (w / tr * 100) if tr else 0
        print(f"{coin:<8}{tr:>7}{w:>4}{d['losses']:>4}{d['pnl']:>12.4f}{wr:>7.1f}")

    # chronology of last 30 closing fills
    print(f"\n=== Last 30 closing fills ===")
    closed_sorted = sorted(closed, key=lambda f: f.get("time", 0))
    for f in closed_sorted[-30:]:
        t = f.get("time", 0)
        print(f"  {ts_to_str(int(t))}  {f.get('coin','?'):<6} side={f.get('side','?'):<3} sz={f.get('sz','?'):>8} px={f.get('px','?'):>10} pnl={float(f['closedPnl']):+.4f} fee={float(f.get('fee',0) or 0):+.4f}")

    # opening fills (entries)
    opens = [f for f in fills if abs(float(f.get("closedPnl", 0) or 0)) < 1e-9]
    print(f"\nopening fills: {len(opens)}")
    per_coin_opens = defaultdict(int)
    for f in opens:
        per_coin_opens[f.get("coin", "?")] += 1
    print("entries per coin:")
    for c, n in sorted(per_coin_opens.items(), key=lambda x: -x[1]):
        print(f"  {c:<8} {n}")


if __name__ == "__main__":
    main()
