"""Per-scan OI snapshotter.

Reads /info metaAndAssetCtxs (one round-trip — no per-coin REST), pulls
openInterest, markPx, dayNtlVlm, funding for each coin in our configured
universe and writes a single row per coin per scan into oi_snapshot.

Designed to be called from main.py's scan loop. Failures are swallowed
with a printed warning so they cannot break the live trading hot path.
"""
from __future__ import annotations
import time
import logging
from typing import Iterable

from config import Config
from hyperliquid_api import HyperliquidAPI
from warehouse import db, writer


def _build_rows(api: HyperliquidAPI, coins: Iterable[str], ts_ms: int) -> list[tuple]:
    """Returns rows ready for writer.insert_oi_snapshot.

    Schema: (coin, ts, oi, mark_px, day_ntl_vlm, funding_rate)
    Multi-dex aware: coins with 'dex:' prefix (e.g. 'flx:OIL') are routed
    via metaAndAssetCtxs?dex=<name> and merged transparently.
    """
    if api.universe is None or api.meta is None:
        api.fetch_meta_and_ctxs()

    # Group coins by dex prefix.
    by_dex: dict[str, list[str]] = {}
    for c in coins:
        d, _ = api.split_dex(c)
        by_dex.setdefault(d, []).append(c)

    # Re-fetch ctxs per dex (they change over time).
    import requests
    by_coin: dict[str, dict] = {}
    for dex_name in by_dex.keys():
        payload: dict = {"type": "metaAndAssetCtxs"}
        if dex_name:
            payload["dex"] = dex_name
        try:
            r = requests.post(Config.INFO_URL, json=payload, timeout=5)
            r.raise_for_status()
            data = r.json()
        except Exception:
            continue
        if not isinstance(data, list) or len(data) < 2:
            continue
        universe = data[0].get("universe", [])
        ctxs = data[1]
        for i, asset in enumerate(universe):
            name = asset.get("name")  # default: 'BTC' / builder: 'flx:OIL'
            if not name or i >= len(ctxs):
                continue
            by_coin[name] = ctxs[i]

    rows: list[tuple] = []
    for coin in coins:
        c = by_coin.get(coin)
        if not c:
            continue
        try:
            oi = float(c.get("openInterest", 0) or 0)
            mark = float(c.get("markPx", 0) or 0) if c.get("markPx") is not None else None
            vlm = float(c.get("dayNtlVlm", 0) or 0)
            fr = float(c.get("funding", 0) or 0) if c.get("funding") is not None else None
            rows.append((coin, int(ts_ms), oi, mark, vlm, fr))
        except Exception:
            continue
    return rows


def snapshot_now(api: HyperliquidAPI, coins: Iterable[str], logger: logging.Logger | None = None) -> int:
    """Take one snapshot and write it. Returns number of rows written.

    Bucketed to the nearest minute so concurrent calls don't write duplicate
    rows for the same coin/timestamp."""
    ts = int(time.time() * 1000)
    ts = (ts // 60_000) * 60_000  # round down to the minute
    try:
        rows = _build_rows(api, coins, ts)
        if not rows:
            return 0
        with db.connect() as conn:
            n = writer.insert_oi_snapshot(conn, rows)
        if logger:
            logger.debug(f"[oi] snapshot {len(rows)} coins ts={ts} (inserted={n})")
        return n
    except Exception as e:  # never raise into the live loop
        if logger:
            logger.warning(f"[oi] snapshot failed: {e}")
        else:
            print(f"[oi] snapshot failed: {e}")
        return 0


def main() -> None:
    """CLI: take a single snapshot for the configured coin universe."""
    api = HyperliquidAPI()
    api.fetch_meta_and_ctxs()
    n = snapshot_now(api, Config.COINS)
    print(f"[oi] wrote {n} rows for {len(Config.COINS)} coins")


if __name__ == "__main__":
    main()
