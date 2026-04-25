"""Bulk + incremental writers for warehouse tables. UPSERT-based so re-runs
are safe and history is never duplicated.
"""
from __future__ import annotations
from typing import Iterable, Sequence

import pandas as pd
from psycopg import Connection
from psycopg.rows import tuple_row


def _records_from_candles(coin: str, df: pd.DataFrame) -> list[tuple]:
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        out.append((coin, int(r["timestamp"]), float(r["open"]), float(r["high"]),
                    float(r["low"]), float(r["close"]), float(r["volume"])))
    return out


def upsert_candles(conn: Connection, table: str, coin: str, df: pd.DataFrame) -> int:
    rows = _records_from_candles(coin, df)
    if not rows:
        return 0
    sql = f"""
        INSERT INTO {table} (coin, ts, o, h, l, c, v)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (coin, ts) DO UPDATE SET
            o=EXCLUDED.o, h=EXCLUDED.h, l=EXCLUDED.l, c=EXCLUDED.c, v=EXCLUDED.v;
    """
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    conn.commit()
    return len(rows)


def upsert_funding(conn: Connection, coin: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    rows = [
        (coin, int(r["timestamp"]), float(r["funding_rate"]), float(r["premium"]))
        for _, r in df.iterrows()
    ]
    sql = """
        INSERT INTO funding_1h (coin, ts, funding_rate, premium)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (coin, ts) DO UPDATE SET
            funding_rate=EXCLUDED.funding_rate, premium=EXCLUDED.premium;
    """
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    conn.commit()
    return len(rows)


def insert_oi_snapshot(conn: Connection, rows: Sequence[tuple]) -> int:
    """rows: iterable of (coin, ts, oi, mark_px, day_ntl_vlm, funding_rate)."""
    rows = list(rows)
    if not rows:
        return 0
    sql = """
        INSERT INTO oi_snapshot (coin, ts, oi, mark_px, day_ntl_vlm, funding_rate)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (coin, ts) DO NOTHING;
    """
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    conn.commit()
    return len(rows)


def log_ingest(conn: Connection, source: str, coin: str | None, last_ts: int | None, rows: int) -> None:
    sql = "INSERT INTO ingest_log (source, coin, last_ts, rows) VALUES (%s, %s, %s, %s);"
    with conn.cursor() as cur:
        cur.execute(sql, (source, coin, last_ts, rows))
    conn.commit()


def get_max_ts(conn: Connection, table: str, coin: str) -> int | None:
    sql = f"SELECT MAX(ts) FROM {table} WHERE coin = %s;"
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(sql, (coin,))
        r = cur.fetchone()
    if not r or r[0] is None:
        return None
    return int(r[0])


__all__ = [
    "upsert_candles", "upsert_funding", "insert_oi_snapshot",
    "log_ingest", "get_max_ts",
]
