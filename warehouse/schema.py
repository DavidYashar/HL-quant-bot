"""SQL schema for the warehouse.

Tables
- candles_1h(coin, ts, o, h, l, c, v)            -- HL hourly OHLCV
- candles_15m(coin, ts, o, h, l, c, v)           -- optional, only if we re-enable 15m
- funding_1h(coin, ts, funding_rate, premium)    -- HL hourly funding payment
- oi_snapshot(coin, ts, oi, mark_px, day_ntl_vlm) -- per-scan snapshot from /info metaAndAssetCtxs
- ingest_log(source, coin, last_ts, rows, run_at) -- bookkeeping for incremental loads

All `ts` columns are BIGINT milliseconds since epoch (matches HL native format).
"""

CANDLES_1H_SQL = """
CREATE TABLE IF NOT EXISTS candles_1h (
    coin       TEXT     NOT NULL,
    ts         BIGINT   NOT NULL,
    o          DOUBLE PRECISION NOT NULL,
    h          DOUBLE PRECISION NOT NULL,
    l          DOUBLE PRECISION NOT NULL,
    c          DOUBLE PRECISION NOT NULL,
    v          DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (coin, ts)
);
CREATE INDEX IF NOT EXISTS idx_candles_1h_ts ON candles_1h(ts);
"""

CANDLES_15M_SQL = """
CREATE TABLE IF NOT EXISTS candles_15m (
    coin       TEXT     NOT NULL,
    ts         BIGINT   NOT NULL,
    o          DOUBLE PRECISION NOT NULL,
    h          DOUBLE PRECISION NOT NULL,
    l          DOUBLE PRECISION NOT NULL,
    c          DOUBLE PRECISION NOT NULL,
    v          DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (coin, ts)
);
CREATE INDEX IF NOT EXISTS idx_candles_15m_ts ON candles_15m(ts);
"""

FUNDING_1H_SQL = """
CREATE TABLE IF NOT EXISTS funding_1h (
    coin          TEXT             NOT NULL,
    ts            BIGINT           NOT NULL,
    funding_rate  DOUBLE PRECISION NOT NULL,
    premium       DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (coin, ts)
);
CREATE INDEX IF NOT EXISTS idx_funding_1h_ts ON funding_1h(ts);
"""

OI_SNAPSHOT_SQL = """
CREATE TABLE IF NOT EXISTS oi_snapshot (
    coin           TEXT             NOT NULL,
    ts             BIGINT           NOT NULL,
    oi             DOUBLE PRECISION NOT NULL,   -- open interest in coin units
    mark_px        DOUBLE PRECISION,
    day_ntl_vlm    DOUBLE PRECISION,
    funding_rate   DOUBLE PRECISION,            -- live funding rate at snapshot time, if available
    PRIMARY KEY (coin, ts)
);
CREATE INDEX IF NOT EXISTS idx_oi_snapshot_ts ON oi_snapshot(ts);
"""

INGEST_LOG_SQL = """
CREATE TABLE IF NOT EXISTS ingest_log (
    id        BIGSERIAL PRIMARY KEY,
    source    TEXT     NOT NULL,           -- 'candles_1h' | 'funding_1h' | 'oi_snapshot' | 'candles_15m'
    coin      TEXT,
    last_ts   BIGINT,
    rows      INTEGER,
    run_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ingest_log_source_run_at
    ON ingest_log(source, run_at DESC);
"""

ALL_DDL = [CANDLES_1H_SQL, CANDLES_15M_SQL, FUNDING_1H_SQL, OI_SNAPSHOT_SQL, INGEST_LOG_SQL]


def create_all(conn) -> None:
    with conn.cursor() as cur:
        for ddl in ALL_DDL:
            cur.execute(ddl)
    conn.commit()


__all__ = ["create_all", "ALL_DDL"]
