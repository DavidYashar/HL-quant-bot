"""Postgres connection helper for the warehouse.

All DB-related tools share a single connection helper so credentials live in
exactly one place (.env). Connections are short-lived per script — this is
intentional. The bot's hot path does not block on DB I/O; only the OI
snapshotter and the weekly cron talk to Postgres.
"""
from __future__ import annotations
import os

import psycopg
from psycopg import Connection

from config import Config  # ensures load_dotenv() ran


def _conn_kwargs() -> dict:
    return {
        "host": os.getenv("PG_HOST", "127.0.0.1"),
        "port": int(os.getenv("PG_PORT", "5432")),
        "dbname": os.getenv("PG_DB", "hl_warehouse"),
        "user": os.getenv("PG_USER", "hl_bot"),
        "password": os.getenv("PG_PASSWORD", ""),
        "connect_timeout": int(os.getenv("PG_CONNECT_TIMEOUT", "5")),
        "application_name": "hl_quant_bot",
    }


def connect() -> Connection:
    """Open a new psycopg3 connection. Caller is responsible for closing it
    (use a `with` block)."""
    return psycopg.connect(**_conn_kwargs())


def admin_conn_kwargs() -> dict:
    """Connection params for the postgres superuser (used by setup_db.py).

    Reads PG_ADMIN_USER / PG_ADMIN_PASSWORD from .env, falling back to the
    standard `postgres` superuser.
    """
    return {
        "host": os.getenv("PG_HOST", "127.0.0.1"),
        "port": int(os.getenv("PG_PORT", "5432")),
        "dbname": "postgres",
        "user": os.getenv("PG_ADMIN_USER", "postgres"),
        "password": os.getenv("PG_ADMIN_PASSWORD", "postgres"),
        "connect_timeout": int(os.getenv("PG_CONNECT_TIMEOUT", "5")),
        "application_name": "hl_quant_bot_admin",
    }


__all__ = ["connect", "admin_conn_kwargs"]
# silence unused import warning
_ = Config
