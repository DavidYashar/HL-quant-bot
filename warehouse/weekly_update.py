"""Weekly cron: append the last N days of candles + funding to the warehouse.

Run on a schedule (Windows Task Scheduler) or manually; idempotent.

Usage:
    python -m warehouse.weekly_update          # last 10 days, all configured coins, 1h
    python -m warehouse.weekly_update 30       # last 30 days
"""
from __future__ import annotations
import sys
import time

from config import Config
from hyperliquid_api import HyperliquidAPI
from warehouse import db, writer
from warehouse.backfill_candles import backfill_one


def main() -> None:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    coins = list(Config.COINS)
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 86_400_000

    api = HyperliquidAPI()
    print(f"weekly_update: appending last {days}d for {len(coins)} coins")
    with db.connect() as conn:
        for coin in coins:
            try:
                # candles 1h
                n_c = backfill_one(api, conn, coin, "1h", days)
                # funding
                df = api.fetch_funding_history(coin, start_ms, end_ms)
                n_f = writer.upsert_funding(conn, coin, df)
                writer.log_ingest(conn, "funding_1h", coin, end_ms, n_f)
                print(f"  {coin}: candles={n_c}  funding={n_f}")
            except Exception as e:
                print(f"  !! {coin}: {e}")


if __name__ == "__main__":
    main()
