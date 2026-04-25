"""One-time DB / role / table setup. Idempotent.

Usage:
  python -m warehouse.setup_db

Reads PG_ADMIN_USER / PG_ADMIN_PASSWORD (defaults postgres/postgres) from .env
to create the bot's database and role, then connects as the bot role and
creates all tables.
"""
from __future__ import annotations
import os

import psycopg
from psycopg import sql

from warehouse import db, schema


def ensure_role_and_db() -> None:
    bot_user = os.getenv("PG_USER", "hl_bot")
    bot_pwd = os.getenv("PG_PASSWORD", "hl_bot_pw")
    bot_db = os.getenv("PG_DB", "hl_warehouse")

    admin = db.admin_conn_kwargs()
    print(f"[setup] connecting as admin user '{admin['user']}' to db 'postgres' ...")
    # autocommit required for CREATE DATABASE
    with psycopg.connect(**admin, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s;", (bot_user,))
            if cur.fetchone() is None:
                print(f"[setup] creating role '{bot_user}' ...")
                cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {};").format(
                    sql.Identifier(bot_user), sql.Literal(bot_pwd)))
            else:
                # update password in case it changed
                cur.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {};").format(
                    sql.Identifier(bot_user), sql.Literal(bot_pwd)))
                print(f"[setup] role '{bot_user}' exists, password refreshed.")

            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (bot_db,))
            if cur.fetchone() is None:
                print(f"[setup] creating database '{bot_db}' owned by '{bot_user}' ...")
                cur.execute(sql.SQL("CREATE DATABASE {} OWNER {};").format(
                    sql.Identifier(bot_db), sql.Identifier(bot_user)))
            else:
                print(f"[setup] database '{bot_db}' exists.")
                # Ensure ownership so the role can DDL.
                cur.execute(sql.SQL("ALTER DATABASE {} OWNER TO {};").format(
                    sql.Identifier(bot_db), sql.Identifier(bot_user)))


def main() -> None:
    ensure_role_and_db()
    print("[setup] connecting as bot user to create tables ...")
    with db.connect() as conn:
        schema.create_all(conn)
    print("[setup] OK — schema ready.")


if __name__ == "__main__":
    main()
