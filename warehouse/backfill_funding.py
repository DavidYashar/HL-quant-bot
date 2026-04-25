"""Backfill HL hourly funding history into Postgres.

Usage:
    python -m warehouse.backfill_funding              # configured coins, 240d
    python -m warehouse.backfill_funding 240 BTC ETH  # custom days + explicit coins
"""
from __future__ import annotations
import sys
import time

from config import Config
from hyperliquid_api import HyperliquidAPI
from warehouse import db, writer


def main() -> None:
    history_days = int(sys.argv[1]) if len(sys.argv) > 1 else 240
    coins = sys.argv[2:] if len(sys.argv) > 2 else list(Config.COINS)

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - history_days * 86_400_000

    api = HyperliquidAPI()
    print(f"backfilling funding for {len(coins)} coins  ~{history_days}d")
    with db.connect() as conn:
        for coin in coins:
            try:
                df = api.fetch_funding_history(coin, start_ms, end_ms)
                n = writer.upsert_funding(conn, coin, df)
                writer.log_ingest(conn, "funding_1h", coin, end_ms, n)
                print(f"  {coin}: {n} rows")
            except Exception as e:
                print(f"  !! {coin}: {e}")


if __name__ == "__main__":
    main()
