"""Split live fills around the Apr 22 22:00 UTC restart to compare pre/post 1H config."""
from __future__ import annotations
import time
from datetime import datetime, timezone
from collections import defaultdict
import logging

from config import Config
from live_execution import LiveExecutor


def main():
    logging.basicConfig(level=logging.WARNING)
    le = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
    le.preflight(logging.getLogger("x"))

    start_ms = int(datetime(2026, 4, 19, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    cutoff_ms = int(datetime(2026, 4, 22, 22, 0, tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int(time.time() * 1000)

    fills = le.fetch_fills_by_time(start_time_ms=start_ms, end_time_ms=end_ms, aggregate_by_time=False)
    closed = [f for f in fills if abs(float(f.get("closedPnl", 0) or 0)) > 1e-9]

    def stats(label, lst):
        wins = [f for f in lst if float(f["closedPnl"]) > 0]
        losses = [f for f in lst if float(f["closedPnl"]) < 0]
        total = sum(float(f["closedPnl"]) for f in lst)
        fees = 0.0
        for f in lst:
            try:
                fees += float(f.get("fee", 0) or 0)
            except Exception:
                pass
        per = defaultdict(lambda: {"w": 0, "l": 0, "pnl": 0.0})
        for f in lst:
            c = f.get("coin", "?")
            p = float(f["closedPnl"])
            per[c]["pnl"] += p
            if p > 0:
                per[c]["w"] += 1
            else:
                per[c]["l"] += 1
        print(f"\n=== {label} (closed fills: {len(lst)}) ===")
        print(f"  wins={len(wins)}  losses={len(losses)}  WR={len(wins)/max(len(lst),1)*100:.1f}%")
        print(f"  gross_pnl = {total:+.4f}   fees = {fees:+.4f}   net = {total-fees:+.4f}")
        if wins:
            print(f"  avg_win  = {sum(float(f['closedPnl']) for f in wins)/len(wins):+.4f}")
        if losses:
            print(f"  avg_loss = {sum(float(f['closedPnl']) for f in losses)/len(losses):+.4f}")
        if wins and losses:
            gw = sum(float(f["closedPnl"]) for f in wins)
            gl = -sum(float(f["closedPnl"]) for f in losses)
            print(f"  PF       = {gw/gl:.3f}")
        print(f"  per coin:")
        for c, d in sorted(per.items(), key=lambda x: -x[1]['pnl']):
            t = d['w'] + d['l']
            print(f"    {c:<7} trades={t:>3}  W/L={d['w']:>2}/{d['l']:<2}  pnl={d['pnl']:+8.3f}  WR={d['w']/max(t,1)*100:>5.1f}%")

    pre = [f for f in closed if int(f.get("time", 0)) < cutoff_ms]
    post = [f for f in closed if int(f.get("time", 0)) >= cutoff_ms]
    stats("PRE-RESTART (old universe, pre 1H config)  Apr 19 -> Apr 22 22:00", pre)
    stats("POST-RESTART (new 1H config)               Apr 22 22:00 -> now", post)

    # open entry timeline post-restart
    print(f"\n=== POST-RESTART entries (opening fills) ===")
    opens_post = [f for f in fills if int(f.get("time", 0)) >= cutoff_ms and abs(float(f.get("closedPnl", 0) or 0)) < 1e-9]
    per_c = defaultdict(int)
    for f in opens_post:
        per_c[f.get("coin", "?")] += 1
    for c, n in sorted(per_c.items(), key=lambda x: -x[1]):
        print(f"  {c:<7} {n}")


if __name__ == "__main__":
    main()
