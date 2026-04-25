"""Read helpers for backtester / future ML scorer."""
from __future__ import annotations

import pandas as pd
from psycopg import Connection
from psycopg.rows import dict_row


def load_candles(conn: Connection, table: str, coin: str,
                 start_ms: int | None = None, end_ms: int | None = None) -> pd.DataFrame:
    """Return a DataFrame[timestamp, open, high, low, close, volume] sorted by ts."""
    where = ["coin = %s"]
    params: list = [coin]
    if start_ms is not None:
        where.append("ts >= %s")
        params.append(int(start_ms))
    if end_ms is not None:
        where.append("ts <= %s")
        params.append(int(end_ms))
    sql = f"""
        SELECT ts AS timestamp, o AS open, h AS high, l AS low, c AS close, v AS volume
        FROM {table}
        WHERE {' AND '.join(where)}
        ORDER BY ts ASC;
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    return pd.DataFrame(rows)


def load_funding(conn: Connection, coin: str,
                 start_ms: int | None = None, end_ms: int | None = None) -> pd.DataFrame:
    where = ["coin = %s"]
    params: list = [coin]
    if start_ms is not None:
        where.append("ts >= %s")
        params.append(int(start_ms))
    if end_ms is not None:
        where.append("ts <= %s")
        params.append(int(end_ms))
    sql = f"""
        SELECT ts AS timestamp, funding_rate, premium
        FROM funding_1h
        WHERE {' AND '.join(where)}
        ORDER BY ts ASC;
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=["timestamp", "funding_rate", "premium"])
    return pd.DataFrame(rows)


def load_oi_history(conn: Connection, coin: str,
                    start_ms: int | None = None, end_ms: int | None = None) -> pd.DataFrame:
    where = ["coin = %s"]
    params: list = [coin]
    if start_ms is not None:
        where.append("ts >= %s")
        params.append(int(start_ms))
    if end_ms is not None:
        where.append("ts <= %s")
        params.append(int(end_ms))
    sql = f"""
        SELECT ts AS timestamp, oi, mark_px, day_ntl_vlm, funding_rate
        FROM oi_snapshot
        WHERE {' AND '.join(where)}
        ORDER BY ts ASC;
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=["timestamp", "oi", "mark_px", "day_ntl_vlm", "funding_rate"])
    return pd.DataFrame(rows)


def coverage_summary(conn: Connection) -> pd.DataFrame:
    """Return a small DF with per-coin row counts and ts ranges per table."""
    parts = []
    for table in ("candles_1h", "funding_1h", "oi_snapshot"):
        sql = f"""
            SELECT %s AS source, coin, COUNT(*) AS rows,
                   MIN(ts) AS min_ts, MAX(ts) AS max_ts
            FROM {table}
            GROUP BY coin
            ORDER BY coin;
        """
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, (table,))
            parts.extend(cur.fetchall())
    if not parts:
        return pd.DataFrame(columns=["source", "coin", "rows", "min_ts", "max_ts"])
    return pd.DataFrame(parts)


__all__ = ["load_candles", "load_funding", "load_oi_history", "coverage_summary"]
