"""Backfill HL candle history into Postgres.

Strategy: HL caps candleSnapshot at ~5000 bars per request. We page backwards
in chunks of `BARS_PER_REQUEST`, oldest-first, until we've reached
`HISTORY_DAYS` ago. Re-runs are safe (UPSERT on (coin, ts)).

Usage:
    python -m warehouse.backfill_candles                 # all configured coins, 1h, 240d
    python -m warehouse.backfill_candles 1h 365          # custom interval/days
    python -m warehouse.backfill_candles 1h 240 BTC ETH  # explicit coin list
"""
from __future__ import annotations
import sys
import time
from datetime import datetime, timezone

from config import Config
from hyperliquid_api import HyperliquidAPI
from warehouse import db, writer

BARS_PER_REQUEST = 5000  # HL practical cap


def _interval_ms(interval: str) -> int:
    table = {
        "1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000,
        "4h": 14_400_000, "1d": 86_400_000,
    }
    return table[interval]


def _table_for(interval: str) -> str:
    if interval == "1h":
        return "candles_1h"
    if interval == "15m":
        return "candles_15m"
    raise ValueError(f"Unsupported interval for warehouse: {interval}")


def _candleSnapshot(api: HyperliquidAPI, coin: str, interval: str, start_ms: int, end_ms: int):
    import requests
    payload = {"type": "candleSnapshot", "req": {
        "coin": coin, "interval": interval,
        "startTime": int(start_ms), "endTime": int(end_ms),
    }}
    r = requests.post(Config.INFO_URL, json=payload, timeout=10)
    r.raise_for_status()
    data = r.json() or []
    rows = []
    for c in data:
        if not isinstance(c, dict):
            continue
        rows.append({
            "timestamp": int(c.get("t", 0)),
            "open": float(c.get("o", 0)),
            "high": float(c.get("h", 0)),
            "low":  float(c.get("l", 0)),
            "close": float(c.get("c", 0)),
            "volume": float(c.get("v", 0)),
        })
    return rows


def backfill_one(api: HyperliquidAPI, conn, coin: str, interval: str, history_days: int) -> int:
    import pandas as pd
    table = _table_for(interval)
    bar_ms = _interval_ms(interval)
    end_ms = int(time.time() * 1000)
    earliest_target = end_ms - history_days * 86_400_000

    cursor = end_ms
    total = 0
    while cursor > earliest_target:
        chunk_start = max(earliest_target, cursor - BARS_PER_REQUEST * bar_ms)
        rows = _candleSnapshot(api, coin, interval, chunk_start, cursor)
        if not rows:
            break
        df = pd.DataFrame(rows).drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
        n = writer.upsert_candles(conn, table, coin, df)
        total += n
        oldest = df["timestamp"].min()
        # If the API returned fewer bars than requested AND the oldest bar is at chunk_start,
        # we've reached the start of available history.
        print(f"  [{coin}] +{n:>5}  oldest={datetime.fromtimestamp(oldest/1000, tz=timezone.utc).isoformat()}")
        if oldest <= chunk_start + bar_ms:  # api returned full or partial; advance
            cursor = oldest - 1
        else:
            cursor = oldest - 1
        if len(rows) < 100:
            # likely end of available history
            break
    writer.log_ingest(conn, table, coin, end_ms, total)
    return total


def main() -> None:
    interval = sys.argv[1] if len(sys.argv) > 1 else "1h"
    history_days = int(sys.argv[2]) if len(sys.argv) > 2 else 240
    coins = sys.argv[3:] if len(sys.argv) > 3 else list(Config.COINS)

    print(f"backfilling {len(coins)} coins  interval={interval}  history={history_days}d")
    api = HyperliquidAPI()
    with db.connect() as conn:
        for coin in coins:
            try:
                n = backfill_one(api, conn, coin, interval, history_days)
                print(f"  -> {coin}: {n} rows total")
            except Exception as e:
                print(f"  !! {coin}: {e}")


if __name__ == "__main__":
    main()
