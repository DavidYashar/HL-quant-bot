import time
import threading
import logging
import os
import json
import glob
from datetime import datetime
from hyperliquid_api import HyperliquidAPI
from config import Config
from live_execution import LiveExecutor
from quant.engine import QuantEngine, QuantConfig, TradeSignal

class FourHourSlotFileHandler(logging.Handler):
    def __init__(self, log_dir: str, prefix: str = "bot", backup_count: int = 60):
        super().__init__()
        self.log_dir = log_dir
        self.prefix = prefix
        self.backup_count = backup_count
        self._file_handler: logging.FileHandler | None = None
        self._current_slot_start: datetime | None = None
        os.makedirs(self.log_dir, exist_ok=True)
        self._roll_if_needed(force=True)

    @staticmethod
    def _slot_start(dt: datetime) -> datetime:
        slot_hour = (dt.hour // 4) * 4
        return dt.replace(hour=slot_hour, minute=0, second=0, microsecond=0)

    def _slot_path(self, slot_start: datetime) -> str:
        # Example: logs/bot_2026-01-27_20-00.log
        return os.path.join(self.log_dir, f"{self.prefix}_{slot_start:%Y-%m-%d_%H-%M}.log")

    def _cleanup_old_logs(self) -> None:
        # If backup_count is 0/None/<=0 we keep all logs.
        if not self.backup_count or self.backup_count <= 0:
            return
        pattern = os.path.join(self.log_dir, f"{self.prefix}_*.log")
        paths = glob.glob(pattern)
        if len(paths) <= self.backup_count:
            return
        paths.sort(key=lambda p: os.path.getmtime(p))
        for old_path in paths[:-self.backup_count]:
            try:
                os.remove(old_path)
            except OSError:
                pass

    def _roll_if_needed(self, force: bool = False) -> None:
        now = datetime.now()
        slot_start = self._slot_start(now)
        if (not force) and (self._current_slot_start == slot_start) and (self._file_handler is not None):
            return

        if self._file_handler is not None:
            try:
                self._file_handler.close()
            finally:
                self._file_handler = None

        self._current_slot_start = slot_start
        path = self._slot_path(slot_start)
        # Explicit append mode so restarts never truncate an existing slot file.
        self._file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
        if self.formatter is not None:
            self._file_handler.setFormatter(self.formatter)
        self._cleanup_old_logs()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._roll_if_needed()
            if self._file_handler is None:
                return
            self._file_handler.emit(record)
        except Exception:
            self.handleError(record)

    def setFormatter(self, fmt):
        super().setFormatter(fmt)
        if self._file_handler is not None:
            self._file_handler.setFormatter(fmt)

    def close(self) -> None:
        try:
            if self._file_handler is not None:
                self._file_handler.close()
        finally:
            self._file_handler = None
            super().close()


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("hyperbot")
    logger.setLevel(logging.INFO)  # Change to DEBUG for more candle details

    # Avoid duplicate handlers if main.py is reloaded/restarted in-process.
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    # Always log to logs/ folder (4-hour rotated files).
    base_dir = os.path.dirname(__file__) or "."
    log_dir = os.path.join(base_dir, "logs")
    file_handler = FourHourSlotFileHandler(log_dir=log_dir, prefix="bot", backup_count=0)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger


logger = setup_logging()

def main():
    logger.info("=== HYPERLIQUID QUANT BOT STARTED ===")
    logger.info(f"Mode: {'PAPER TRADING (mainnet data)' if Config.PAPER_TRADING else 'LIVE TRADING'}")

    api = HyperliquidAPI()

    # Build quant config from env / defaults
    coins = Config.COINS if Config.COINS else ["BTC", "ETH", "HYPE"]
    lev_map = Config.COIN_LEVERAGE_MAP if hasattr(Config, "COIN_LEVERAGE_MAP") else {}
    # Fill defaults for coins not in the map
    for c in coins:
        if c not in lev_map:
            lev_map[c] = 20

    qcfg = QuantConfig(
        coins=coins,
        leverage_map=lev_map,
        max_positions=len(coins),
        per_coin_overrides=getattr(Config, "COIN_STRATEGY_OVERRIDES", {}) or {},
    )

    logger.info(f"Coins: {qcfg.coins} | Threshold: {qcfg.entry_threshold} | "
                f"TP: {qcfg.tp_atr_mult}x ATR | SL: {qcfg.sl_atr_mult}x ATR | "
                f"Risk: {qcfg.risk_pct}% | Cooldown: {qcfg.cooldown_bars} bars")
    if qcfg.per_coin_overrides:
        for _c, _ov in qcfg.per_coin_overrides.items():
            _ov_str = " ".join(f"{k}={v}" for k, v in _ov.items())
            logger.info(f"  [override] {_c}: {_ov_str}")

    engine = QuantEngine(api, logger, qcfg)

    # ── Paper trading state ──
    paper_equity = Config.MOCK_EQUITY if Config.PAPER_TRADING else 0.0
    paper_positions: dict[str, dict] = {}  # coin -> {side, entry, tp, sl, size, margin, signal}

    # ── Live executor (only when not paper) ──
    live_executor: LiveExecutor | None = None
    if not Config.PAPER_TRADING:
        live_executor = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
        live_executor.preflight(logger)
        paper_equity = live_executor.fetch_equity()

    engine.set_starting_equity(paper_equity)
    logger.info(f"Starting equity: ${paper_equity:.2f}")

    # ── Trade history ──
    trade_log_path = os.path.join("logs", "quant_trades.json")
    os.makedirs(os.path.dirname(trade_log_path), exist_ok=True)
    trade_history: list[dict] = []
    if os.path.exists(trade_log_path):
        try:
            with open(trade_log_path, "r") as f:
                trade_history = json.load(f)
            logger.info(f"Resumed {len(trade_history)} trades from {trade_log_path}")
        except Exception:
            trade_history = []

    def _save_trades():
        try:
            with open(trade_log_path, "w") as f:
                json.dump(trade_history, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save trades: {e}")

    def _get_equity() -> float:
        nonlocal paper_equity
        if Config.PAPER_TRADING or live_executor is None:
            return paper_equity
        try:
            return live_executor.fetch_equity()
        except Exception:
            return paper_equity

    def _get_open_sides() -> dict[str, str]:
        """Return {coin: side} for open positions."""
        if Config.PAPER_TRADING:
            return {c: p["side"] for c, p in paper_positions.items()}
        if live_executor is None:
            return {}
        try:
            positions = live_executor.fetch_open_positions()
            return {p["coin"]: p["side"] for p in positions}
        except Exception:
            return {}

    # ── Paper TP/SL check ──
    def _check_paper_exits():
        nonlocal paper_equity
        if not Config.PAPER_TRADING:
            return
        closed = []
        for coin, pos in paper_positions.items():
            try:
                # Get current price from API l2Book mid price
                book = api.fetch_l2_book(coin)
                bids = book.get("bids", [])
                asks = book.get("asks", [])
                if not bids or not asks:
                    continue
                mid = (bids[0]["px"] + asks[0]["px"]) / 2.0

                hit_tp = False
                hit_sl = False
                if pos["side"] == "long":
                    if mid >= pos["tp"]:
                        hit_tp = True
                    elif mid <= pos["sl"]:
                        hit_sl = True
                else:
                    if mid <= pos["tp"]:
                        hit_tp = True
                    elif mid >= pos["sl"]:
                        hit_sl = True

                if hit_tp or hit_sl:
                    exit_price = pos["tp"] if hit_tp else pos["sl"]
                    reason = "TP" if hit_tp else "SL"
                    if pos["side"] == "long":
                        pnl = pos["size"] * (exit_price - pos["entry"])
                    else:
                        pnl = pos["size"] * (pos["entry"] - exit_price)
                    # Deduct fees
                    fee = pos["size"] * (pos["entry"] + exit_price) * 0.035 / 100.0
                    pnl -= fee
                    paper_equity += pnl

                    logger.info(
                        f"[PAPER EXIT] {coin} {pos['side']} → {reason} | "
                        f"entry={pos['entry']:.2f} exit={exit_price:.2f} | "
                        f"PnL=${pnl:+.2f} | equity=${paper_equity:.2f}"
                    )
                    trade_history.append({
                        "coin": coin, "side": pos["side"],
                        "entry": pos["entry"], "exit": exit_price,
                        "pnl": round(pnl, 2), "reason": reason,
                        "score": pos.get("score", 0), "regime": pos.get("regime", ""),
                        "ts": int(time.time() * 1000),
                    })
                    _save_trades()
                    engine.record_exit(coin, pnl=pnl)
                    closed.append(coin)
            except Exception as e:
                logger.debug(f"Paper exit check error for {coin}: {e}")

        for coin in closed:
            del paper_positions[coin]

    # ── Live position tracking (for exit detection + cooldown) ──
    live_tracked: dict[str, dict] = {}  # coin -> {side, entry, tp, sl, score, regime, ts}

    def _check_live_exits(open_sides: dict[str, str]):
        """Detect when tracked live positions have been closed by TP/SL on exchange."""
        closed = []
        for coin, info in live_tracked.items():
            if coin not in open_sides:
                # Position no longer open — TP/SL was hit on exchange
                # Fetch realized PnL from exchange for this coin in the trade window
                pnl_val: float | None = None
                try:
                    if live_executor is not None:
                        entry_ts = int(info.get("ts", 0)) or int(time.time() * 1000) - 86400000
                        pnl_val, _ = live_executor.fetch_closed_pnl_for_coin(
                            coin=coin,
                            start_time_ms=entry_ts - 30000,
                            end_time_ms=int(time.time() * 1000) + 60000,
                        )
                except Exception as e:
                    logger.debug(f"PnL fetch failed for {coin}: {e}")
                logger.info(
                    f"[LIVE EXIT] {coin} {info['side']} position closed | "
                    f"entry={info['entry']:.2f} TP={info['tp']:.2f} SL={info['sl']:.2f} | "
                    f"pnl={'$%+.3f' % pnl_val if pnl_val is not None else 'N/A'} | "
                    f"score={info.get('score', 0):+.1f} regime={info.get('regime', '')}"
                )
                trade_history.append({
                    "coin": coin, "side": info["side"],
                    "entry": info["entry"], "tp": info["tp"], "sl": info["sl"],
                    "pnl": round(pnl_val, 3) if pnl_val is not None else None,
                    "score": info.get("score", 0), "regime": info.get("regime", ""),
                    "entry_ts": info.get("ts", 0),
                    "exit_ts": int(time.time() * 1000),
                })
                _save_trades()
                engine.record_exit(coin, pnl=pnl_val)
                closed.append(coin)
        for coin in closed:
            del live_tracked[coin]

    # ── Main scan cycle ──
    stop_event = threading.Event()
    SCAN_INTERVAL = 60  # seconds between scans (1 minute)
    _scan_count = 0

    # Warehouse: lazy import + env-gated. Failures must NEVER raise into the
    # live trading hot path, so snapshot_now() catches everything internally.
    _warehouse_oi_enabled = os.getenv("WAREHOUSE_OI_SNAPSHOT", "true").lower() == "true"
    _warehouse_snapshot = None
    if _warehouse_oi_enabled:
        try:
            from warehouse.snapshot_oi import snapshot_now as _warehouse_snapshot  # type: ignore
            logger.info("[warehouse] OI snapshotter enabled (writes to oi_snapshot table per scan)")
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"[warehouse] OI snapshotter disabled (import failed): {_e}")
            _warehouse_snapshot = None

    def scan_cycle():
        nonlocal paper_equity, _scan_count
        while not stop_event.is_set():
            try:
                equity = _get_equity()
                open_sides = _get_open_sides()

                signals = engine.evaluate_all(
                    equity,
                    open_sides,
                    equity_for_coin=(
                        live_executor.fetch_equity_for_coin
                        if (live_executor is not None and not Config.PAPER_TRADING)
                        else None
                    ),
                )

                # Warehouse: take an OI snapshot once per scan. Internal try/except
                # in snapshot_now() guarantees this can't break the trading loop.
                if _warehouse_snapshot is not None:
                    try:
                        # Trade list + warehouse-only extras (e.g. coins we want
                        # OI history for so future ML can evaluate them, but are
                        # not yet in the live trading universe).
                        _extra = [c.strip() for c in os.getenv("WAREHOUSE_EXTRA_COINS", "").split(",") if c.strip()]
                        _wh_coins = list(Config.COINS) + [c for c in _extra if c not in Config.COINS]
                        _warehouse_snapshot(api, _wh_coins, logger)
                    except Exception as _e:  # extra belt-and-braces
                        logger.debug(f"[warehouse] snapshot top-level error: {_e}")

                for sig in signals:
                    if Config.PAPER_TRADING:
                        # Paper entry
                        paper_positions[sig.coin] = {
                            "side": sig.side,
                            "entry": sig.entry_price,
                            "tp": sig.tp_price,
                            "sl": sig.sl_price,
                            "size": sig.size,
                            "margin": sig.margin,
                            "score": sig.score,
                            "regime": sig.regime,
                            "ts": int(time.time() * 1000),
                        }
                        logger.info(
                            f"[PAPER ENTRY] {sig.coin} {sig.side.upper()} | "
                            f"score={sig.score:+.1f} regime={sig.regime} | "
                            f"entry={sig.entry_price:.2f} TP={sig.tp_price:.2f} SL={sig.sl_price:.2f} | "
                            f"size={sig.size:.6f} margin=${sig.margin:.2f}"
                        )
                    else:
                        # Live entry via executor
                        if live_executor is None:
                            continue
                        max_lev = api.max_leverage_map.get(sig.coin)
                        result = live_executor.enter_with_atr_tpsl(
                            coin=sig.coin,
                            side=sig.side,
                            entry_price=sig.entry_price,
                            tp_price=sig.tp_price,
                            sl_price=sig.sl_price,
                            max_leverage=max_lev,
                            logger=logger,
                            size_override=sig.size,
                        )
                        if result.ok:
                            logger.info(
                                f"[LIVE ENTRY] {sig.coin} {sig.side.upper()} OK | "
                                f"score={sig.score:+.1f} | size={result.size:.6f} "
                                f"margin=${result.margin_est:.2f}"
                            )
                            live_tracked[sig.coin] = {
                                "side": sig.side,
                                "entry": result.entry_price,
                                "tp": result.tp_price,
                                "sl": result.sl_price,
                                "score": sig.score,
                                "regime": sig.regime,
                                "ts": int(time.time() * 1000),
                            }
                        else:
                            logger.warning(
                                f"[LIVE ENTRY] {sig.coin} {sig.side.upper()} FAILED | "
                                f"errors={result.tpsl_errors}"
                            )

                # Check if live positions were closed by exchange TP/SL
                # Re-fetch positions so newly-entered coins are visible
                # (using the stale open_sides would falsely detect an exit)
                if not Config.PAPER_TRADING and live_tracked:
                    fresh_sides = _get_open_sides()
                    _check_live_exits(fresh_sides)

                # Log status every 15 minutes (every 15th scan), or when signals fired
                _scan_count += 1
                if signals or _scan_count % 15 == 0:
                    fresh_sides = _get_open_sides() if not Config.PAPER_TRADING else open_sides
                    engine.log_status(equity, fresh_sides, live_executor=live_executor)

            except Exception as e:
                logger.warning(f"Scan cycle error (safe skip): {e}")
                import traceback
                logger.debug(traceback.format_exc())

            stop_event.wait(timeout=SCAN_INTERVAL)

    def paper_exit_poller():
        while not stop_event.is_set():
            try:
                _check_paper_exits()
            except Exception as e:
                logger.debug(f"Paper exit poller error: {e}")
            time.sleep(5)

    # Start threads
    threading.Thread(target=scan_cycle, daemon=True).start()
    if Config.PAPER_TRADING:
        threading.Thread(target=paper_exit_poller, daemon=True).start()

    logger.info(f"Quant bot running – scan interval: {SCAN_INTERVAL}s")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stop_event.set()
        logger.info("Bot stopped by user")

if __name__ == "__main__":
    main()