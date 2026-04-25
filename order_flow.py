"""Real-time order flow tracking via WebSocket.

Manages two WS feeds:
  1. Hyperliquid  — trades (perp fills) + l2Book (perp depth)
  2. Binance      — aggTrade (spot fills) + depth20@100ms (spot depth)

Exposes thread-safe rolling aggregations:
  - CVD (Cumulative Volume Delta) over 1m / 5m / 15m windows
  - Whale trade detection (trades > threshold USD)
  - Live order book state (imbalance, spread, depth)
"""

import time
import json
import threading
import websocket
from collections import deque
from typing import Dict


# ── Rolling window sizes (seconds) ──────────────────────────────
_WINDOWS = {"1m": 60, "5m": 300, "15m": 900}

# Buffer limits
_TRADE_BUF_MAX = 10_000  # per-coin per-source
_WHALE_BUF_MAX = 500
_WHALE_THRESHOLD_USD = 200_000   # scoring buffer: trades >= this enter whale aggregation


class OrderFlowTracker:
    """Thread-safe order flow aggregator fed by WS callbacks."""

    def __init__(self, coins: list[str], logger=None):
        self._coins = [c.upper() for c in coins]
        self._logger = logger
        self._lock = threading.Lock()

        # Per-coin rolling trade buffers: {ts, side, sz_usd, px}
        self._perp_trades: Dict[str, deque] = {
            c: deque(maxlen=_TRADE_BUF_MAX) for c in self._coins
        }
        self._spot_trades: Dict[str, deque] = {
            c: deque(maxlen=_TRADE_BUF_MAX) for c in self._coins
        }
        # Whale trades (both sources combined)
        self._whales: Dict[str, deque] = {
            c: deque(maxlen=_WHALE_BUF_MAX) for c in self._coins
        }

        # Live book state from depth streams
        self._perp_book: Dict[str, dict] = {}  # coin -> {bid_depth, ask_depth, imbalance, ...}
        self._spot_book: Dict[str, dict] = {}

        # Binance WS plumbing
        self._binance_ws: websocket.WebSocketApp | None = None  # type: ignore[attr-defined]
        self._binance_reconnect_lock = threading.Lock()
        self._binance_reconnecting = False

    # ── Public query API ────────────────────────────────────────

    def get_cvd(self, coin: str, window: str = "5m", source: str = "perp") -> dict:
        """CVD (buy_vol - sell_vol) over a rolling window.

        source: "perp" (HL) or "spot" (Binance).
        Returns {cvd, buy_vol, sell_vol, trade_count, window}.
        """
        coin = coin.upper()
        secs = _WINDOWS.get(window, 300)
        cutoff = time.time() - secs
        buf_map = self._perp_trades if source == "perp" else self._spot_trades

        buy_vol = 0.0
        sell_vol = 0.0
        count = 0

        with self._lock:
            buf = buf_map.get(coin)
            if not buf:
                return {"cvd": 0, "buy_vol": 0, "sell_vol": 0, "trade_count": 0,
                        "window": window, "buf_size": 0}
            buf_size = len(buf)
            # Full scan (no break) — robust against out-of-order timestamps
            # from initial subscription batches.
            for t in buf:
                if t["ts"] < cutoff:
                    continue
                if t["side"] == "buy":
                    buy_vol += t["sz_usd"]
                else:
                    sell_vol += t["sz_usd"]
                count += 1

        return {
            "cvd": buy_vol - sell_vol,
            "buy_vol": buy_vol,
            "sell_vol": sell_vol,
            "trade_count": count,
            "window": window,
            "buf_size": buf_size,
        }

    def get_whale_summary(self, coin: str, window_s: int = 300) -> dict:
        """Whale trade summary over *window_s* seconds.

        Returns {whale_buys, whale_sells, whale_buy_vol, whale_sell_vol, net_whale}.
        """
        coin = coin.upper()
        cutoff = time.time() - window_s
        buys = sells = 0
        buy_vol = sell_vol = 0.0

        with self._lock:
            buf = self._whales.get(coin)
            if not buf:
                return {"whale_buys": 0, "whale_sells": 0,
                        "whale_buy_vol": 0, "whale_sell_vol": 0, "net_whale": 0}
            for w in buf:
                if w["ts"] < cutoff:
                    continue
                if w["side"] == "buy":
                    buys += 1
                    buy_vol += w["sz_usd"]
                else:
                    sells += 1
                    sell_vol += w["sz_usd"]

        return {
            "whale_buys": buys,
            "whale_sells": sells,
            "whale_buy_vol": buy_vol,
            "whale_sell_vol": sell_vol,
            "net_whale": buy_vol - sell_vol,
        }

    def get_live_book(self, coin: str) -> dict:
        """Return both perp and spot live book states.

        Returns {perp: {...}, spot: {...}}.
        """
        coin = coin.upper()
        with self._lock:
            return {
                "perp": dict(self._perp_book.get(coin, {})),
                "spot": dict(self._spot_book.get(coin, {})),
            }

    def get_flow_snapshot(self, coin: str) -> dict:
        """Full flow state snapshot used by the composite scorer."""
        perp_5 = self.get_cvd(coin, "5m", "perp")
        spot_5 = self.get_cvd(coin, "5m", "spot")
        perp_1 = self.get_cvd(coin, "1m", "perp")
        perp_15 = self.get_cvd(coin, "15m", "perp")
        whales = self.get_whale_summary(coin, 300)
        book = self.get_live_book(coin)

        perp_bk = book.get("perp", {})
        spot_bk = book.get("spot", {})

        return {
            "perp_cvd_1m": perp_1["cvd"],
            "perp_cvd_5m": perp_5["cvd"],
            "perp_cvd_15m": perp_15["cvd"],
            "perp_buy_vol_5m": perp_5["buy_vol"],
            "perp_sell_vol_5m": perp_5["sell_vol"],
            "perp_trade_count_5m": perp_5["trade_count"],
            "perp_buf_size": perp_5.get("buf_size", 0),
            "spot_cvd_5m": spot_5["cvd"],
            "spot_buy_vol_5m": spot_5["buy_vol"],
            "spot_sell_vol_5m": spot_5["sell_vol"],
            "whale_buys_5m": whales["whale_buys"],
            "whale_sells_5m": whales["whale_sells"],
            "net_whale_usd": whales["net_whale"],
            "perp_live_imb": perp_bk.get("imbalance", 0.5),
            "spot_live_imb": spot_bk.get("imbalance", 0.5),
            "perp_spread_bps": perp_bk.get("spread_bps", 0),
            "spot_spread_bps": spot_bk.get("spread_bps", 0),
        }

    # ── HL WS message router (called from HyperliquidAPI.on_message) ─

    def handle_hl_message(self, data: dict):
        """Route an already-parsed HL WS message to the right handler."""
        channel = data.get("channel")
        if channel == "trades":
            self._process_hl_trades(data.get("data", []))
        elif channel == "l2Book":
            self._process_hl_book(data.get("data", {}))

    def _process_hl_trades(self, trades: list):
        now = time.time()
        for t in trades:
            coin = str(t.get("coin", "")).upper()
            if coin not in self._perp_trades:
                continue
            px = float(t.get("px", 0))
            sz = float(t.get("sz", 0))
            sz_usd = px * sz
            side = "buy" if t.get("side") == "A" else "sell"
            raw_ts = t.get("time", 0)
            # Coerce to numeric — HL may send string timestamps.
            try:
                raw_ts = float(raw_ts)
            except (TypeError, ValueError):
                raw_ts = 0
            if raw_ts > 1e12:
                raw_ts = raw_ts / 1000.0
            ts = raw_ts if raw_ts > 1e9 else now  # must look like epoch seconds

            entry = {"ts": ts, "side": side, "sz_usd": sz_usd, "px": px}

            with self._lock:
                self._perp_trades[coin].append(entry)
                if sz_usd >= _WHALE_THRESHOLD_USD:
                    self._whales[coin].append(entry)

    def _process_hl_book(self, data: dict):
        coin = str(data.get("coin", "")).upper()
        if coin not in self._perp_trades:
            return
        levels = data.get("levels", [])
        if len(levels) < 2:
            return

        bids = levels[0]
        asks = levels[1]

        bid_depth = sum(float(b.get("px", 0)) * float(b.get("sz", 0)) for b in bids)
        ask_depth = sum(float(a.get("px", 0)) * float(a.get("sz", 0)) for a in asks)
        total = bid_depth + ask_depth
        imbalance = bid_depth / total if total > 0 else 0.5

        best_bid = float(bids[0].get("px", 0)) if bids else 0
        best_ask = float(asks[0].get("px", 0)) if asks else 0
        spread_bps = 0.0
        if best_bid > 0 and best_ask > 0:
            mid = (best_bid + best_ask) / 2
            spread_bps = (best_ask - best_bid) / mid * 10_000

        ts = data.get("time", 0)
        if ts > 1e12:
            ts = ts / 1000.0

        raw_bids = [{"px": float(b.get("px", 0)), "sz": float(b.get("sz", 0))} for b in bids]
        raw_asks = [{"px": float(a.get("px", 0)), "sz": float(a.get("sz", 0))} for a in asks]

        with self._lock:
            self._perp_book[coin] = {
                "bid_depth": bid_depth,
                "ask_depth": ask_depth,
                "imbalance": imbalance,
                "spread_bps": spread_bps,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "ts": ts or time.time(),
                "raw_bids": raw_bids,
                "raw_asks": raw_asks,
            }

    # ── Binance WS ──────────────────────────────────────────────

    def start_binance_ws(self):
        """Connect to Binance combined stream for all tracked coins."""
        streams = []
        for coin in self._coins:
            sym = coin.lower() + "usdt"
            streams.append(f"{sym}@aggTrade")
            streams.append(f"{sym}@depth20@100ms")

        url = "wss://stream.binance.com:9443/stream?streams=" + "/".join(streams)

        def on_message(ws, message):
            try:
                data = json.loads(message)
                stream = data.get("stream", "")
                payload = data.get("data", {})
                if "@aggTrade" in stream:
                    self._process_binance_trade(payload)
                elif "@depth20" in stream:
                    self._process_binance_depth(payload, stream)
            except Exception as e:
                if self._logger:
                    self._logger.debug(f"Binance WS parse error: {e}")

        def on_error(ws, error):
            if self._logger:
                self._logger.warning(f"Binance WS error: {error}")

        def on_close(ws, *args):
            if self._logger:
                self._logger.warning("Binance WS closed – reconnecting in 5s…")

            with self._binance_reconnect_lock:
                if self._binance_reconnecting:
                    return
                self._binance_reconnecting = True

            def _reconnect():
                try:
                    time.sleep(5)
                    self.start_binance_ws()
                finally:
                    with self._binance_reconnect_lock:
                        self._binance_reconnecting = False

            threading.Thread(target=_reconnect, name="binance-ws-reconnect", daemon=True).start()

        def on_open(ws):
            pass
            # if self._logger:
            #     self._logger.info(f"Binance WS connected ({len(streams)} streams)")

        self._binance_ws = websocket.WebSocketApp(  # type: ignore[attr-defined]
            url,
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
            on_close=on_close,
        )
        t = threading.Thread(
            target=self._binance_ws.run_forever,
            kwargs={"ping_interval": 30, "ping_timeout": 20},
            name="binance-ws",
            daemon=True,
        )
        t.start()

    def _process_binance_trade(self, data: dict):
        symbol = str(data.get("s", "")).upper()
        coin = symbol.replace("USDT", "")
        if coin not in self._spot_trades:
            return

        px = float(data.get("p", 0))
        qty = float(data.get("q", 0))
        sz_usd = px * qty
        # m=true → buyer is market maker → seller-initiated (sell)
        side = "sell" if data.get("m", False) else "buy"
        ts = data.get("T", 0)
        if ts > 1e12:
            ts = ts / 1000.0

        entry = {"ts": ts or time.time(), "side": side, "sz_usd": sz_usd, "px": px}

        with self._lock:
            self._spot_trades[coin].append(entry)
            if sz_usd >= _WHALE_THRESHOLD_USD:
                self._whales[coin].append(entry)

    def _process_binance_depth(self, data: dict, stream: str):
        symbol = stream.split("@")[0].upper()
        coin = symbol.replace("USDT", "")
        if coin not in self._spot_trades:
            return

        bids = data.get("bids", [])
        asks = data.get("asks", [])

        bid_depth = sum(float(b[0]) * float(b[1]) for b in bids if len(b) >= 2)
        ask_depth = sum(float(a[0]) * float(a[1]) for a in asks if len(a) >= 2)
        total = bid_depth + ask_depth
        imbalance = bid_depth / total if total > 0 else 0.5

        best_bid = float(bids[0][0]) if bids else 0
        best_ask = float(asks[0][0]) if asks else 0
        spread_bps = 0.0
        if best_bid > 0 and best_ask > 0:
            mid = (best_bid + best_ask) / 2
            spread_bps = (best_ask - best_bid) / mid * 10_000

        raw_bids = [{"px": float(b[0]), "sz": float(b[1])} for b in bids if len(b) >= 2]
        raw_asks = [{"px": float(a[0]), "sz": float(a[1])} for a in asks if len(a) >= 2]

        with self._lock:
            self._spot_book[coin] = {
                "bid_depth": bid_depth,
                "ask_depth": ask_depth,
                "imbalance": imbalance,
                "spread_bps": spread_bps,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "ts": time.time(),
                "raw_bids": raw_bids,
                "raw_asks": raw_asks,
            }
