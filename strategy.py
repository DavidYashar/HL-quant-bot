import pandas as pd
import numpy as np
import requests
import time
import threading
import json
import os
from collections import deque
from datetime import datetime, timezone
from typing import Literal, Dict, Any
from hyperliquid_api import HyperliquidAPI
from config import Config
from live_execution import LiveExecutor

try:
    from winotify import Notification as _WinNotify, audio
    _has_winotify = True
except ImportError:
    _WinNotify = None
    _has_winotify = False

class TradingStrategy:
    @staticmethod
    def _to_int(v: Any) -> int | None:
        try:
            if isinstance(v, bool):
                return None
            if isinstance(v, int):
                return int(v)
            if isinstance(v, float) and float(v).is_integer():
                return int(v)
            if isinstance(v, str) and v.strip() != "":
                return int(v)
        except Exception:
            return None
        return None

    @staticmethod
    def _to_float(v: Any) -> float | None:
        try:
            if isinstance(v, bool):
                return None
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str) and v.strip() != "":
                return float(v)
        except Exception:
            return None
        return None

    def __init__(self, api: HyperliquidAPI, logger):
        self.api = api
        self.logger = logger
        self.positions: Dict[str, Dict] = {}  # Simulated (paper) or tracking real
        # Paper simulation balances:
        # - cash: available (unreserved) funds
        # - margin_in_use: reserved margin across open positions
        self.cash = float(Config.MOCK_EQUITY) if Config.PAPER_TRADING else None
        self.margin_in_use: float = 0.0
        # Event log (append-only) + trade ledger (status is updated over time)
        self.trade_history: list[dict[str, Any]] = []
        self.trades: dict[str, dict[str, Any]] = {}
        self._trade_seq: int = 0
        self._realized_pnl: float = 0.0
        self._wins: int = 0
        self._losses: int = 0
        self._entries: int = 0
        self._exits: int = 0
        self._lock = threading.RLock()
        # Guard against concurrent live entries from scan loop + WS callback.
        # Without this, two threads can both pass the `coin not in positions` check
        # and submit two live entry orders before either writes local state.
        self._live_entry_inflight: set[str] = set()
        self._last_no_cash_log_ts: float = 0.0

        # Live: throttle TP/SL presence checks so we don't spam /info.
        self._last_live_tpsl_check_ts: dict[str, float] = {}
        # Live: throttle TP/SL repair attempts (cancel+replace bracket orders).
        self._last_live_tpsl_repair_ts: dict[str, float] = {}

        # Live equity cache: if the API briefly fails, keep reporting the last known value.
        self._last_live_equity: float | None = None

        # Live realized PnL refresh throttle (exchange closedPnl can be delayed).
        self._last_live_pnl_refresh_ts: float = 0.0

        # Live entry cooldowns to avoid spamming repeated failed submissions.
        # coin -> unix_ts_until
        self._live_entry_cooldown_until: dict[str, float] = {}
        self._last_live_entry_cooldown_log_ts: dict[str, float] = {}
        # coin -> last dust-sweep attempt timestamp
        self._last_live_dust_close_ts: dict[str, float] = {}

        # SL cooldown: block re-entry on a coin after a losing trade.
        self._sl_exit_cooldown_until: dict[str, float] = {}
        # RSI-neutral cooldown: after SL, require RSI to visit neutral range before re-entry.
        # coin -> True means "waiting for RSI to return to 30-70 range".
        self._sl_rsi_neutral_required: dict[str, bool] = {}

        # ── RSI standby (reversal entry) state ──────────────────────
        # When RSI crosses a threshold (≤30 or ≥70) the bot does NOT enter immediately.
        # Instead it enters "standby": it monitors RSI and waits for it to reverse
        # back to the threshold (touch 30 going UP for long, touch 70 going DOWN for short).
        # State per coin:
        #   None = idle (no threshold crossed)
        #   {"side": "long"|"short", "extreme": float} = standby, tracking deepest RSI
        self._rsi_standby: dict[str, dict | None] = {}

        # WS signal spam guard: per-coin de-dup by (signal, closed_candle_ts)
        self._last_ws_signal_key: dict[str, str] = {}
        # WS entry attempt throttle: per-coin timestamp
        self._last_ws_entry_attempt_ts: dict[str, float] = {}

        # Closed-trade history output: avoid duplicate writes per trade_id.
        self._history_written_trade_ids: set[str] = set()

        # Live on-exchange position sync throttle.
        self._last_live_sync_ts: float = 0.0

        # Live: guard against transient/partial exchange snapshots that would falsely
        # mark an on-exchange position as closed.
        # coin -> {first_missing_ts: float, misses: int}
        self._live_missing_exch_pos: dict[str, dict[str, Any]] = {}

        self._live: LiveExecutor | None = None
        if not Config.PAPER_TRADING:
            # Live executor is used for real order placement and (optional) bot-side TP/SL fallback.
            self._live = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)

        # ── Order book rolling buffer (Phase 1-3) ──────────────────────
        # Stores last 6 snapshots per coin (6 × 5 min = 30 min window).
        # Each entry: {ts, perp_imb, spot_imb, perp_bid_depth, perp_ask_depth,
        #              spot_bid_depth, spot_ask_depth, divergence, perp_walls, spot_walls}
        self._book_history: Dict[str, deque] = {}  # coin -> deque(maxlen=6)
        # Tracks consecutive readings of the same divergence type.
        self._div_streak: Dict[str, tuple] = {}    # coin -> (div_type, count)
        # Last composite score per coin (for notification cooldown).
        self._last_composite_score: Dict[str, float] = {}
        self._composite_alert_cooldown: Dict[str, float] = {}  # coin -> last alert ts
        COMPOSITE_ALERT_COOLDOWN_S = 1800  # 30 min between composite alerts

        # ── Real-time order flow tracker (Phase 2 WS) ─────────────
        self._flow_tracker = None  # set via set_flow_tracker()

        # Resume state if enabled and status.json exists (live mode: counters only).
        if Config.RESUME_FROM_STATUS_JSON:
            self._resume_from_status_json(Config.STATUS_JSON_PATH)

        # Ensure trade_history.json exists so external dashboards can rely on it.
        try:
            thp = str(getattr(Config, "TRADE_HISTORY_JSON_PATH", "") or "").strip()
            if thp and (not os.path.exists(thp)):
                os.makedirs(os.path.dirname(thp) or ".", exist_ok=True)
                tmp = f"{thp}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump([], f, indent=2, sort_keys=True)
                os.replace(tmp, thp)
        except Exception as e:
            self.logger.warning(f"Trade history init failed (safe skip): {e}")

        # Initialize trade_history de-dup state and backfill any CLOSED trades (with PnL)
        # from the resumed ledger. This is important because we intentionally do not persist
        # the full trade ledger JSON in live mode.
        try:
            self._load_trade_history_written_ids()
            self._backfill_trade_history_from_ledger()
        except Exception as e:
            self.logger.warning(f"Trade history backfill failed (safe skip): {e}")

    def _load_trade_history_written_ids(self) -> None:
        """Populate _history_written_trade_ids from existing trade_history.json."""
        path = str(getattr(Config, "TRADE_HISTORY_JSON_PATH", "") or "").strip()
        if not path or (not os.path.exists(path)):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                return
            for r in data:
                if isinstance(r, dict):
                    tid = str(r.get("trade_id") or "").strip()
                    if tid:
                        self._history_written_trade_ids.add(tid)
        except Exception:
            return

    def _backfill_trade_history_from_ledger(self) -> None:
        """Write any CLOSED trades (with numeric PnL) that aren't in trade_history yet."""
        # Snapshot list outside lock.
        with self._lock:
            trades = list(self.trades.values())
        # Stable order: oldest first.
        trades.sort(key=lambda t: str(t.get("closed_at") or t.get("opened_at") or ""))
        for t in trades:
            try:
                if str(t.get("status", "")).upper() != "CLOSED":
                    continue
                pnl = t.get("pnl")
                if not isinstance(pnl, (int, float)):
                    continue
                tid = str(t.get("trade_id") or "").strip()
                if not tid:
                    continue
                self._maybe_write_closed_trade_to_history(tid)
            except Exception:
                continue

    def _append_trade_history(self, record: dict[str, Any]) -> None:
        """Append a CLOSED trade record into Config.TRADE_HISTORY_JSON_PATH.

        File format: JSON list (array) of trade records.
        """
        path = str(getattr(Config, "TRADE_HISTORY_JSON_PATH", "") or "").strip()
        if not path:
            return

        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        try:
            existing: list[dict[str, Any]] = []
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    existing = [x for x in data if isinstance(x, dict)]
            existing.append(dict(record))
            tmp_path = f"{path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, sort_keys=True)
            os.replace(tmp_path, path)
        except Exception as e:
            self.logger.warning(f"Trade history append failed (safe skip): {e}")

    def _remove_trade_from_history(self, trade_id: str) -> None:
        """Remove a trade_id from trade_history.json if present.

        Used only to repair false-closures in live mode.
        """
        tid = str(trade_id or "").strip()
        if not tid:
            return
        path = str(getattr(Config, "TRADE_HISTORY_JSON_PATH", "") or "").strip()
        if not path:
            return
        try:
            if not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list) or not data:
                return
            new_data = [r for r in data if not (isinstance(r, dict) and str(r.get("trade_id") or "") == tid)]
            if len(new_data) == len(data):
                return
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(new_data, f, indent=2, sort_keys=True)
            os.replace(tmp, path)
            self._history_written_trade_ids.discard(tid)
            self.logger.warning(f"[LIVE HISTORY REPAIR] removed false-closed trade_id={tid} from trade_history.json")
        except Exception as e:
            self.logger.warning(f"[LIVE HISTORY REPAIR] failed to remove trade_id={tid} (safe skip): {e}")

    def _maybe_write_closed_trade_to_history(self, trade_id: str) -> None:
        """Write CLOSED trade to trade_history.json once PnL is known."""
        tid = str(trade_id or "").strip()
        if not tid:
            return
        if tid in self._history_written_trade_ids:
            return

        with self._lock:
            t = self.trades.get(tid)
            if not isinstance(t, dict):
                return
            if str(t.get("status", "")).upper() != "CLOSED":
                return
            pnl = t.get("pnl")
            if not isinstance(pnl, (int, float)):
                return

            record = {
                "trade_id": str(t.get("trade_id") or tid),
                "coin": str(t.get("coin") or ""),
                "side": str(t.get("side") or ""),
                "opened_at": str(t.get("opened_at") or ""),
                "closed_at": str(t.get("closed_at") or ""),
                "entry_price": float(t.get("entry_price") or 0.0),
                "exit_price": float(t.get("exit_price") or 0.0),
                "size": float(t.get("size") or 0.0),
                "leverage": int(t.get("leverage") or 1),
                "margin": float(t.get("margin") or 0.0),
                "notional": float(t.get("notional") or 0.0),
                "tp_price": float(t.get("tp_price") or 0.0),
                "sl_price": float(t.get("sl_price") or 0.0),
                "fallback_watch": bool(t.get("fallback_watch", False)),
                "reason": str(t.get("reason") or ""),
                "pnl": float(pnl),
                "result": "win" if float(pnl) >= 0 else "loss",
                "pnl_source": str(t.get("pnl_source") or ""),
                "pnl_refreshed_at": str(t.get("pnl_refreshed_at") or ""),
            }

        self._append_trade_history(record)
        self._history_written_trade_ids.add(tid)

    def set_flow_tracker(self, tracker) -> None:
        """Attach a live OrderFlowTracker for real-time WS data."""
        self._flow_tracker = tracker

    def _resume_from_status_json(self, path: str) -> None:
        try:
            if not path or not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)

            expected_mode = "paper" if Config.PAPER_TRADING else "live"
            if str(data.get("mode", expected_mode)) != expected_mode:
                return

            funds = data.get("funds") or {}
            cash = funds.get("cash_available")
            margin = funds.get("margin_in_use")

            with self._lock:
                # Cash/margin only resume in paper mode.
                if Config.PAPER_TRADING:
                    if isinstance(cash, (int, float)):
                        self.cash = float(cash)
                    if isinstance(margin, (int, float)):
                        self.margin_in_use = float(margin)

                # Resume counters / pnl.
                for key, attr in (
                    ("realized_pnl", "_realized_pnl"),
                    ("wins", "_wins"),
                    ("losses", "_losses"),
                    ("entries", "_entries"),
                    ("exits", "_exits"),
                ):
                    val = data.get(key)
                    if isinstance(val, (int, float)):
                        setattr(self, attr, type(getattr(self, attr))(val))

                # Resume open positions only in paper mode.
                self.positions.clear()
                if Config.PAPER_TRADING:
                    def _maybe_float(x: Any) -> float | None:
                        if isinstance(x, (int, float)):
                            return float(x)
                        if isinstance(x, str):
                            s = x.strip()
                            if not s:
                                return None
                            try:
                                return float(s)
                            except Exception:
                                return None
                        return None

                    def _maybe_int(x: Any) -> int | None:
                        if isinstance(x, bool):
                            return int(x)
                        if isinstance(x, int):
                            return int(x)
                        if isinstance(x, float):
                            try:
                                return int(x)
                            except Exception:
                                return None
                        if isinstance(x, str):
                            s = x.strip()
                            if not s:
                                return None
                            try:
                                return int(float(s))
                            except Exception:
                                return None
                        return None

                    for p in (data.get("open_positions") or []):
                        try:
                            coin = str(p.get("coin"))
                            if not coin:
                                continue
                            side = str(p.get("side"))
                            if side not in ("long", "short"):
                                continue
                            entry_price = _maybe_float(p.get("entry_price"))
                            size = _maybe_float(p.get("size"))
                            tp_price = _maybe_float(p.get("tp_price"))
                            sl_price = _maybe_float(p.get("sl_price"))
                            if entry_price is None or size is None or tp_price is None or sl_price is None:
                                continue
                            trade_id = str(p.get("trade_id", ""))

                            leverage = int(_maybe_int(p.get("leverage")) or 0)
                            margin_used = float(_maybe_float(p.get("margin")) or 0.0)
                            notional_raw = _maybe_float(p.get("notional"))
                            notional = float(notional_raw) if notional_raw is not None else float(entry_price * size)
                            if leverage <= 0:
                                leverage = self._paper_effective_leverage(coin)
                            self.positions[coin] = {
                                "side": side,
                                "entry_price": float(entry_price),
                                "size": float(size),
                                "tp_price": float(tp_price),
                                "sl_price": float(sl_price),
                                "trade_id": trade_id,
                                "leverage": int(leverage),
                                "margin": float(margin_used),
                                "notional": float(notional),
                            }
                        except Exception:
                            continue

                # Resume trade ledger.
                # IMPORTANT: the status snapshot intentionally truncates trades for readability,
                # so in live mode we prefer resuming from TRADES_JSON_PATH when available.
                trades_payload = (data.get("trades") or [])
                trades_path = str(getattr(Config, "TRADES_JSON_PATH", "") or "").strip()
                loaded_full_ledger = False
                if (not Config.PAPER_TRADING) and trades_path and os.path.exists(trades_path):
                    try:
                        with open(trades_path, "r", encoding="utf-8") as tf:
                            tdata = json.load(tf) or {}
                        if isinstance(tdata, dict) and isinstance(tdata.get("trades"), list):
                            trades_payload = tdata.get("trades") or []
                            loaded_full_ledger = True
                            self.logger.info(f"[RESUME] Loaded full trade ledger from {trades_path} | trades={len(trades_payload)}")
                    except Exception as e:
                        self.logger.warning(f"[RESUME] Failed to load trade ledger {trades_path} (safe skip): {e}")

                self.trades.clear()
                max_seq = 0
                for t in trades_payload:
                    try:
                        tid = str(t.get("trade_id", ""))
                        if not tid:
                            continue
                        self.trades[tid] = dict(t)
                        # trade ids look like: t{seq}_{coin}_{ms}
                        if tid.startswith("t"):
                            n = ""
                            for ch in tid[1:]:
                                if ch.isdigit():
                                    n += ch
                                else:
                                    break
                            if n:
                                max_seq = max(max_seq, int(n))
                    except Exception:
                        continue
                self._trade_seq = max(self._trade_seq, max_seq)

                # Live mode: clean up stale OPEN trades that no longer exist on-exchange.
                # (Older versions could pop `positions` without marking the trade CLOSED.)
                if (not Config.PAPER_TRADING) and bool(Config.LIVE_TRADING):
                    try:
                        if self._live is None:
                            self._live = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
                        for tid, t in list(self.trades.items()):
                            if str(t.get("status", "")).upper() != "OPEN":
                                continue
                            coin = str(t.get("coin") or "")
                            if not coin:
                                continue
                            try:
                                szi = float(self._live.get_position_size(coin))
                            except Exception:
                                continue
                            if abs(szi) > 0.0:
                                continue
                            px = self.api.get_current_price(coin)
                            if px is None:
                                px = float(t.get("entry_price", 0.0) or 0.0)
                            self.trades[tid].update(
                                {
                                    "closed_at": self._now_iso(),
                                    "status": "CLOSED",
                                    "reason": "RESUME_RECONCILE_CLOSED",
                                    "exit_price": float(px),
                                    "pnl": None,
                                }
                            )
                    except Exception as e:
                        self.logger.warning(f"[RESUME] Live reconcile of OPEN trades failed (safe skip): {e}")

            if Config.PAPER_TRADING:
                self.logger.info(
                    f"[RESUME] Loaded paper state from {path} | cash={float(self.cash or 0.0):.2f} "
                    f"margin_in_use={float(self.margin_in_use or 0.0):.2f} open={len(self.positions)} trades={len(self.trades)}"
                )
            else:
                self.logger.info(f"[RESUME] Loaded live ledger from {path} | trades={len(self.trades)}")

                # Live mode: only recompute counters if we loaded a *full* ledger.
                # If we did not, `self.trades` may be truncated (status snapshot is intentionally short),
                # and recomputing would undercount entries/exits and confuse monitoring.
                if bool(loaded_full_ledger):
                    try:
                        entries = int(len(self.trades))
                        exits = 0
                        wins = 0
                        losses = 0
                        realized = 0.0
                        for t in self.trades.values():
                            if str(t.get("status", "")).upper() != "CLOSED":
                                continue
                            exits += 1
                            pnl = t.get("pnl")
                            if isinstance(pnl, (int, float)):
                                realized += float(pnl)
                                if float(pnl) >= 0:
                                    wins += 1
                                else:
                                    losses += 1
                        self._entries = int(entries)
                        self._exits = int(exits)
                        self._wins = int(wins)
                        self._losses = int(losses)
                        self._realized_pnl = float(realized)
                    except Exception as e:
                        self.logger.warning(f"[RESUME] Live counter recompute failed (safe skip): {e}")

        except Exception as e:
            self.logger.warning(f"[RESUME] Failed to load {path} (safe skip): {e}")

    def _paper_balance(self) -> float:
        """Cash + reserved margin (excludes unrealized PnL)."""
        if not Config.PAPER_TRADING:
            return float(self.get_account_equity())
        return float(self.cash or 0.0) + float(self.margin_in_use or 0.0)

    def live_preflight(self) -> None:
        if Config.PAPER_TRADING:
            return
        if self._live is None:
            self._live = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
        self._live.preflight(self.logger)

    def _live_try_open(
        self,
        coin: str,
        side: Literal["long", "short"],
        entry_price: float,
        tp_price: float,
        sl_price: float,
        source: str,
    ) -> None:
        if Config.PAPER_TRADING:
            return

        # Shadow mode: PAPER_TRADING=false but LIVE_TRADING=false
        if not Config.LIVE_TRADING:
            self.logger.info(f"[LIVE SHADOW] {coin} {side.upper()} signal (no orders) | source={source}")
            return

        if self._live is None:
            self._live = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)

        # Prevent duplicate live entry submissions for the same coin.
        with self._lock:
            if coin in self.positions:
                return
            cd_until = float(self._live_entry_cooldown_until.get(coin, 0.0) or 0.0)
            if cd_until and time.time() < cd_until:
                last_log = float(self._last_live_entry_cooldown_log_ts.get(coin, 0.0) or 0.0)
                if (time.time() - last_log) > 30.0:
                    self._last_live_entry_cooldown_log_ts[coin] = time.time()
                    self.logger.warning(
                        f"[LIVE ENTRY COOLDOWN] {coin} skipping entry attempts for {cd_until - time.time():.0f}s"
                    )
                return
            if coin in self._live_entry_inflight:
                return
            self._live_entry_inflight.add(coin)

        # Extra safety: if the exchange already has a position, do not submit another entry.
        # This protects against transient reconciliation issues clearing local state.
        try:
            if self._live is not None:
                exch_szi = float(self._live.get_position_size(coin) or 0.0)
                if abs(exch_szi) > 0.0:
                    self.logger.warning(f"[LIVE ENTRY SKIP] {coin} exchange already has position szi={exch_szi}")
                    with self._lock:
                        self._live_entry_inflight.discard(coin)
                    # Best-effort refresh snapshot so JSON reflects exchange truth.
                    self.export_status_snapshot()
                    return
        except Exception as e:
            # If we cannot verify, continue with normal flow (but keep inflight guard).
            self.logger.warning(f"[LIVE ENTRY PRECHECK] {coin} position check failed (skipping entry): {e}")
            with self._lock:
                self._live_entry_inflight.discard(coin)
            return

        max_lev: int | None = None
        ex_max_lev: int | None = None
        if Config.LIVE_USE_MAX_LEVERAGE:
            try:
                ex_max_lev = self.api.get_max_leverage(coin)
            except Exception:
                ex_max_lev = None

        # Per-coin leverage from COIN_LEVERAGE_MAP takes priority (e.g. BTC:30, ETH:25).
        coin_lev = Config.COIN_LEVERAGE_MAP.get(coin.upper())
        lev_cap = max(1, int(getattr(Config, "LIVE_MAX_LEVERAGE_CAP", 30)))
        if coin_lev is not None:
            # Use configured per-coin leverage, but don't exceed exchange max.
            target_lev = int(coin_lev)
            if ex_max_lev is not None:
                max_lev = min(target_lev, int(ex_max_lev))
            else:
                max_lev = target_lev
        elif ex_max_lev is not None:
            max_lev = min(int(ex_max_lev), int(lev_cap))
        else:
            max_lev = None

        try:
            res = self._live.enter_with_atr_tpsl(
                coin=coin,
                side=side,
                entry_price=float(entry_price),
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                max_leverage=max_lev,
                logger=self.logger,
            )
        except Exception:
            with self._lock:
                self._live_entry_inflight.discard(coin)
            raise

        # Always persist the per-order statuses (even on failure) for debugging.
        self._record_trade_event(
            {
                "type": "LIVE_TPSL_ATTEMPT",
                "source": source,
                "coin": coin,
                "side": side,
                "entry_price": float(entry_price),
                "tp_price": float(tp_price),
                "sl_price": float(sl_price),
                "lev_cap": int(lev_cap),
                # exchange_max_leverage: raw exchange limit (can be > bot cap)
                "exchange_max_leverage": int(ex_max_lev or 0),
                # max_leverage: leverage used by the bot (already capped)
                "max_leverage": int(max_lev or 0),
                # applied_leverage: leverage actually used in sizing / updateLeverage
                "applied_leverage": int(getattr(res, "leverage", 0) or 0),
                "entry_resp": res.entry_resp,
                "tpsl_resp": res.tpsl_resp,
                "tpsl_errors": list(res.tpsl_errors),
                "tpsl_orders_seen": int(res.tpsl_orders_seen),
                "fallback_watch": bool(res.fallback_watch),
            }
        )

        if not res.ok:
            self.logger.warning(f"[LIVE ENTRY FAILED] {coin} {side.upper()} errors={res.tpsl_errors}")

            # Cool down on sizing/cap failures (common when global cap is nearly full or coin min-size is large).
            try:
                errs = [str(e) for e in (res.tpsl_errors or [])]
                if any(
                    k in " ".join(errs)
                    for k in (
                        "size_round_down_to_zero",
                        "insufficient_margin_for_min_size",
                        "global_margin_cap_reached",
                        "cash_available_below_min",
                    )
                ):
                    # Default: 120s cooldown to avoid spamming logs.
                    self._live_entry_cooldown_until[coin] = time.time() + 120.0

                # Transient /info anomalies sometimes yield equity=0; back off briefly.
                if any("equity_or_price_invalid" in e for e in errs):
                    self._live_entry_cooldown_until[coin] = time.time() + 60.0
            except Exception:
                pass

            with self._lock:
                self._live_entry_inflight.discard(coin)
            return

        entry_fill: dict[str, Any] | None = None
        try:
            if self._live is not None:
                entry_fill = self._live.parse_order_fill(res.entry_resp)
        except Exception:
            entry_fill = None

        trade_id = self._new_trade_id(coin)
        opened_ms = int(time.time() * 1000)
        with self._lock:
            if coin in self.positions:
                self._live_entry_inflight.discard(coin)
                return
            self._entries += 1
            self.positions[coin] = {
                "side": side,
                "entry_price": float(res.entry_price),
                "size": float(res.size),
                "tp_price": float(res.tp_price),
                "sl_price": float(res.sl_price),
                "trade_id": trade_id,
                "leverage": int(res.leverage),
                "margin": float(res.margin_est),
                "notional": float(res.notional),
                "fallback_watch": bool(res.fallback_watch),
                "entry_oid": self._to_int(entry_fill.get("oid") if isinstance(entry_fill, dict) else None),
            }
            self.trades[trade_id] = {
                "trade_id": trade_id,
                "coin": coin,
                "side": side,
                "entry_price": float(res.entry_price),
                "size": float(res.size),
                "tp_price": float(res.tp_price),
                "sl_price": float(res.sl_price),
                "opened_at": self._now_iso(),
                "opened_ms": int(opened_ms),
                "status": "OPEN",
                "leverage": int(res.leverage),
                "margin": float(res.margin_est),
                "notional": float(res.notional),
                "tpsl_orders_seen": int(res.tpsl_orders_seen),
                "tpsl_errors": list(res.tpsl_errors),
                "fallback_watch": bool(res.fallback_watch),
                "entry_oid": self._to_int(entry_fill.get("oid") if isinstance(entry_fill, dict) else None),
                "entry_fill_px": self._to_float(entry_fill.get("avgPx") if isinstance(entry_fill, dict) else None),
            }

            # Entry is now committed in local state.
            self._live_entry_inflight.discard(coin)

        self.logger.info(
            f"[LIVE ENTRY] {coin} {side.upper()} @ {res.entry_price:.4f} | lev={res.leverage} "
            f"notional={res.notional:.2f} size={res.size:.6f} | TP={res.tp_price:.4f} SL={res.sl_price:.4f} "
            f"tpsl_seen={res.tpsl_orders_seen} fallback_watch={res.fallback_watch}"
        )

        self._record_trade_event(
            {
                "type": "ENTRY",
                "source": source,
                "coin": coin,
                "side": side,
                "trade_id": trade_id,
                "entry_price": float(res.entry_price),
                "size": float(res.size),
                "tp_price": float(res.tp_price),
                "sl_price": float(res.sl_price),
                "leverage": int(res.leverage),
                "margin": float(res.margin_est),
                "notional": float(res.notional),
                "tpsl_orders_seen": int(res.tpsl_orders_seen),
                "tpsl_errors": list(res.tpsl_errors),
                "fallback_watch": bool(res.fallback_watch),
            }
        )
        self.export_status_snapshot()

    def _paper_log_no_cash(self, reason: str = "") -> None:
        now = time.time()
        # Avoid spamming every scan cycle.
        if now - self._last_no_cash_log_ts < 60:
            return
        self._last_no_cash_log_ts = now
        self.logger.warning(
            f"[FUNDS] No available cash for new trades | cash={float(self.cash or 0.0):.2f} "
            f"margin_in_use={float(self.margin_in_use or 0.0):.2f} balance={self._paper_balance():.2f} "
            f"open={len(self.positions)} {('| ' + reason) if reason else ''}"
        )

    def _paper_effective_leverage(self, coin: str) -> int:
        # Per-coin leverage from COIN_LEVERAGE_MAP (e.g. BTC:30, ETH:25)
        coin_lev = Config.COIN_LEVERAGE_MAP.get(coin.upper())
        if coin_lev is not None:
            return max(1, int(coin_lev))
        lev: int | None = None
        if Config.PAPER_USE_MAX_LEVERAGE:
            try:
                lev = self.api.get_max_leverage(coin)
            except Exception:
                lev = None
        if lev is None:
            lev = int(Config.PAPER_FIXED_LEVERAGE)
        return max(1, int(lev))

    def _paper_target_margin(self) -> float:
        """How much margin to reserve for the next trade, based on current balance."""
        balance = self._paper_balance()
        pct = float(Config.PAPER_MARGIN_PER_TRADE_PCT)
        target = balance * (pct / 100.0)
        return max(0.0, float(target))

    def _paper_try_open(self, coin: str, side: Literal["long", "short"], entry_price: float, tp_price: float, sl_price: float, source: str) -> None:
        """Open a simulated paper position, reserving margin from cash and sizing by leverage."""
        if not Config.PAPER_TRADING:
            return
        if entry_price <= 0:
            return

        with self._lock:
            if coin in self.positions:
                return
            cash = float(self.cash or 0.0)

        if cash <= 0:
            self._paper_log_no_cash("cash<=0")
            return

        margin_target = self._paper_target_margin()
        margin = min(cash, margin_target)
        if margin < float(Config.PAPER_MIN_MARGIN):
            self._paper_log_no_cash(f"cash={cash:.2f} < min_margin={float(Config.PAPER_MIN_MARGIN):.2f}")
            return

        leverage = self._paper_effective_leverage(coin)
        notional = margin * float(leverage)
        size = notional / float(entry_price)

        trade_id = self._new_trade_id(coin)
        with self._lock:
            if coin in self.positions:
                return

            self.cash = float(self.cash or 0.0) - float(margin)
            self.margin_in_use = float(self.margin_in_use or 0.0) + float(margin)
            self._entries += 1

            self.positions[coin] = {
                "side": side,
                "entry_price": float(entry_price),
                "size": float(size),
                "tp_price": float(tp_price),
                "sl_price": float(sl_price),
                "trade_id": trade_id,
                "leverage": int(leverage),
                "margin": float(margin),
                "notional": float(notional),
            }

            self.trades[trade_id] = {
                "trade_id": trade_id,
                "coin": coin,
                "side": side,
                "entry_price": float(entry_price),
                "size": float(size),
                "tp_price": float(tp_price),
                "sl_price": float(sl_price),
                "opened_at": self._now_iso(),
                "status": "OPEN",
                "leverage": int(leverage),
                "margin": float(margin),
                "notional": float(notional),
            }

        self.logger.info(
            f"[PAPER ENTRY] {coin} {side.upper()} @ {entry_price:.4f} | "
            f"margin={margin:.2f} lev={leverage} notional={notional:.2f} size={size:.6f} | "
            f"TP={tp_price:.4f} SL={sl_price:.4f} | cash_left={float(self.cash or 0.0):.2f}"
        )

        self._record_trade_event(
            {
                "type": "ENTRY",
                "source": source,
                "coin": coin,
                "side": side,
                "trade_id": trade_id,
                "entry_price": float(entry_price),
                "size": float(size),
                "tp_price": float(tp_price),
                "sl_price": float(sl_price),
                "leverage": int(leverage),
                "margin": float(margin),
                "notional": float(notional),
                "cash_after": float(self.cash or 0.0),
            }
        )
        self.export_status_snapshot()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _iso_to_ms(iso_ts: str) -> int | None:
        try:
            if not iso_ts:
                return None
            dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            return None

    def _record_trade_event(self, event: dict[str, Any]) -> None:
        if "ts" not in event:
            event["ts"] = self._now_iso()
        with self._lock:
            self.trade_history.append(event)

    def _new_trade_id(self, coin: str) -> str:
        with self._lock:
            self._trade_seq += 1
            seq = self._trade_seq
        # Keep it readable and unique enough for a single runtime session.
        return f"t{seq}_{coin}_{int(time.time() * 1000)}"

    @staticmethod
    def _pnl_label(pnl: float, eps: float = 1e-9) -> str:
        if pnl > eps:
            return "PROFIT"
        if pnl < -eps:
            return "LOSS"
        return "FLAT"

    def _write_json_atomic(self, path: str, payload: dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        os.replace(tmp_path, path)

    def export_status_snapshot(self) -> None:
        """Reconcile live state and persist closed trades into trade_history.json."""
        try:
            # Live: always reconcile state from exchange so trades reflect real positions.
            try:
                self._sync_live_state_from_exchange()
            except Exception as e:
                self.logger.warning(f"[LIVE SYNC] sync failed (safe skip): {e}")
            # Persist any CLOSED trades with known PnL into trade_history.json.
            try:
                self._backfill_trade_history_from_ledger()
            except Exception as e:
                self.logger.warning(f"[LIVE HISTORY] backfill failed (safe skip): {e}")

            # Live: best-effort refresh of exchange-reported realized PnL for recently closed trades.
            try:
                self._refresh_recent_closed_pnl_from_exchange()
            except Exception as e:
                self.logger.warning(f"[LIVE PNL] refresh failed (safe skip): {e}")
        except Exception as e:
            self.logger.warning(f"Status export failed (safe skip): {e}")

    def _sync_live_state_from_exchange(self) -> None:
        """Reconcile local positions/trades against Hyperliquid user_state.

        Goal: even after a restart (or if local state is empty), live snapshots should show
        the real on-exchange open positions and at least one OPEN trade record per position.
        """
        if Config.PAPER_TRADING or (self._live is None):
            return

        now = time.time()
        # Keep it light: export can run frequently.
        if (now - float(self._last_live_sync_ts or 0.0)) < 5.0:
            return
        self._last_live_sync_ts = now

        exch_positions = self._live.fetch_open_positions()
        exch_by_coin: dict[str, dict[str, Any]] = {
            str(p.get("coin")): p for p in exch_positions if isinstance(p, dict) and str(p.get("coin") or "")
        }

        # If the exchange claims there are *zero* open positions but margin used is non-zero,
        # treat this as a transient/partial snapshot and do NOT close anything locally.
        try:
            funds = self._live.fetch_funds_summary()
            margin_used_now = funds.get("margin_used")
            if (not exch_by_coin) and isinstance(margin_used_now, (int, float)) and float(margin_used_now) > 0.0:
                # Quick retry: sometimes clearinghouseState briefly returns empty positions.
                for _ in range(2):
                    time.sleep(0.25)
                    exch_positions = self._live.fetch_open_positions()
                    exch_by_coin = {
                        str(p.get("coin")): p
                        for p in exch_positions
                        if isinstance(p, dict) and str(p.get("coin") or "")
                    }
                    if exch_by_coin:
                        break

            if (not exch_by_coin) and isinstance(margin_used_now, (int, float)) and float(margin_used_now) > 0.0:
                self.logger.warning(
                    f"[LIVE SYNC] suspicious snapshot persists: exch_positions=0 but margin_used={float(margin_used_now):.6f}; keeping last known local state"
                )
                return
        except Exception:
            pass

        def _calc_tp_sl(entry_px: float, side: str) -> tuple[float, float]:
            e = float(entry_px or 0.0)
            tp_pct = float(getattr(Config, "TP_PERCENT", 0.0) or 0.0) / 100.0
            sl_pct = float(getattr(Config, "SL_PERCENT", 0.0) or 0.0) / 100.0
            if e <= 0.0:
                return (0.0, 0.0)
            if side == "short":
                return (e * (1.0 - tp_pct), e * (1.0 + sl_pct))
            return (e * (1.0 + tp_pct), e * (1.0 - sl_pct))

        def _find_open_trade_id(coin: str) -> str | None:
            for tid, t in self.trades.items():
                try:
                    if str(t.get("coin")) != str(coin):
                        continue
                    if str(t.get("status", "")).upper() != "OPEN":
                        continue
                    return str(tid)
                except Exception:
                    continue
            return None

        def _find_recent_false_close_candidate(coin: str, entry_px: float) -> str | None:
            """If we recently sync-closed a trade but the exchange still shows it open, reuse/reopen it."""
            try:
                now2 = time.time()
                best_tid = None
                best_age = 1e18
                for tid, t in self.trades.items():
                    if not isinstance(t, dict):
                        continue
                    if str(t.get("coin")) != str(coin):
                        continue
                    if str(t.get("status", "")).upper() != "CLOSED":
                        continue
                    if str(t.get("reason", "")) != "EXCHANGE_SYNC_CLOSED":
                        continue
                    closed_at = str(t.get("closed_at") or "")
                    closed_ms = self._iso_to_ms(closed_at) if closed_at else None
                    if closed_ms is None:
                        continue
                    age_s = max(0.0, now2 - float(closed_ms) / 1000.0)
                    if age_s > 600.0:
                        continue
                    ep_old = t.get("entry_price")
                    if not isinstance(ep_old, (int, float)):
                        continue
                    # Very tight match: if it's a different new position, entry price will differ.
                    if float(entry_px) <= 0 or float(ep_old) <= 0:
                        continue
                    rel = abs(float(ep_old) - float(entry_px)) / float(entry_px)
                    if rel > 0.002:
                        continue
                    if age_s < best_age:
                        best_age = age_s
                        best_tid = str(tid)
                return best_tid
            except Exception:
                return None

        with self._lock:
            local_coins = set(self.positions.keys())
            exch_coins = set(exch_by_coin.keys())

            # Clear missing tracking for coins that are confirmed present on exchange.
            for c in list(exch_coins):
                self._live_missing_exch_pos.pop(str(c), None)

            # Close local positions that no longer exist on exchange.
            for coin in list(local_coins - exch_coins):
                # Require repeated confirmation before treating it as closed.
                miss = self._live_missing_exch_pos.get(str(coin)) or {"first_missing_ts": now, "misses": 0}
                miss["misses"] = int(miss.get("misses") or 0) + 1
                miss.setdefault("first_missing_ts", now)
                self._live_missing_exch_pos[str(coin)] = miss
                elapsed = float(now) - float(miss.get("first_missing_ts") or now)
                if int(miss["misses"]) < 2 or elapsed < 15.0:
                    continue

                # Double-check once before closing.
                try:
                    if self._live is not None and abs(float(self._live.get_position_size(str(coin)) or 0.0)) > 0.0:
                        # Still open; clear missing marker and keep local state.
                        self._live_missing_exch_pos.pop(str(coin), None)
                        continue
                except Exception:
                    # If we cannot verify, do not close.
                    continue

                try:
                    pos = self.positions.get(coin) or {}
                    trade_id = str(pos.get("trade_id") or "")
                    if trade_id and trade_id in self.trades and str(self.trades[trade_id].get("status", "")).upper() == "OPEN":
                        self.trades[trade_id].update(
                            {
                                "closed_at": self._now_iso(),
                                "status": "CLOSED",
                                "reason": "EXCHANGE_SYNC_CLOSED",
                                "exit_price": float(self.api.get_current_price(coin) or float(pos.get("entry_price", 0.0) or 0.0)),
                                "pnl": None,
                            }
                        )
                    self.positions.pop(coin, None)
                except Exception:
                    self.positions.pop(coin, None)

            # Ensure every on-exchange position is represented locally.
            for coin, ep in exch_by_coin.items():
                if not coin:
                    continue
                side = str(ep.get("side") or "long")
                entry_price = float(ep.get("entry_price") or 0.0)
                size = float(ep.get("size") or 0.0)
                leverage = ep.get("leverage")
                margin = ep.get("margin")
                notional = ep.get("notional")
                unreal_pnl_ex = ep.get("unrealized_pnl")

                existing = self.positions.get(coin) or {}
                trade_id = str(existing.get("trade_id") or "")
                if not trade_id:
                    tid = _find_open_trade_id(coin)
                    if tid:
                        trade_id = str(tid)
                    else:
                        # Repair: if we falsely sync-closed this coin very recently, reopen that trade_id.
                        cand = _find_recent_false_close_candidate(coin, float(entry_price))
                        if cand and cand in self.trades:
                            t_c = self.trades.get(cand) or {}
                            if isinstance(t_c, dict):
                                t_c.pop("closed_at", None)
                                t_c.pop("exit_price", None)
                                t_c.pop("pnl", None)
                                t_c.pop("pnl_source", None)
                                t_c["status"] = "OPEN"
                                t_c["reason"] = "EXCHANGE_SYNC_REOPEN"
                            trade_id = str(cand)
                            # If it was wrongly written to trade_history.json, remove it.
                            self._remove_trade_from_history(str(cand))
                        else:
                            trade_id = str(self._new_trade_id(coin))

                # Create missing OPEN trade (e.g. bot restarted while position stayed open).
                if trade_id not in self.trades:
                    tp_guess, sl_guess = _calc_tp_sl(entry_price, side)
                    self.trades[trade_id] = {
                        "trade_id": trade_id,
                        "coin": coin,
                        "side": side,
                        "opened_at": self._now_iso(),
                        "opened_ms": int(time.time() * 1000),
                        "status": "OPEN",
                        "reason": "EXCHANGE_SYNC_OPEN",
                        "entry_price": float(entry_price),
                        "size": float(size),
                        "tp_price": float(tp_guess),
                        "sl_price": float(sl_guess),
                        "leverage": int(leverage) if isinstance(leverage, int) else (int(leverage) if isinstance(leverage, (float, str)) and str(leverage).strip() else 1),
                        "margin": float(margin) if isinstance(margin, (int, float)) else 0.0,
                        "notional": float(notional) if isinstance(notional, (int, float)) else float(entry_price * size),
                        "synced_from_exchange": True,
                    }
                else:
                    # Keep trade up-to-date (best-effort) without overwriting close info.
                    t = self.trades[trade_id]
                    if str(t.get("status", "")).upper() == "OPEN":
                        t["side"] = side
                        t["entry_price"] = float(entry_price)
                        t["size"] = float(size)
                        if isinstance(leverage, int):
                            t["leverage"] = int(leverage)
                        if isinstance(margin, (int, float)):
                            t["margin"] = float(margin)
                        if isinstance(notional, (int, float)):
                            t["notional"] = float(notional)

                # Ensure local position exists for snapshot/reporting.
                tp = existing.get("tp_price")
                sl = existing.get("sl_price")
                if (not isinstance(tp, (int, float))) or (not isinstance(sl, (int, float))):
                    # On restart in live mode, positions are reconstructed from exchange state.
                    # If we have a persisted OPEN trade record for this coin, prefer its TP/SL
                    # (which may be ATR-based) over the percent-based guess.
                    t_rec = self.trades.get(trade_id) if trade_id else None
                    tp_rec = t_rec.get("tp_price") if isinstance(t_rec, dict) else None
                    sl_rec = t_rec.get("sl_price") if isinstance(t_rec, dict) else None
                    if isinstance(tp_rec, (int, float)) and isinstance(sl_rec, (int, float)):
                        tp = float(tp_rec)
                        sl = float(sl_rec)
                    else:
                        tp_guess, sl_guess = _calc_tp_sl(entry_price, side)
                        tp = float(tp_guess)
                        sl = float(sl_guess)

                self.positions[coin] = {
                    "side": side,
                    "entry_price": float(entry_price),
                    "size": float(size),
                    "tp_price": float(tp),
                    "sl_price": float(sl),
                    "trade_id": trade_id,
                    "leverage": int(self.trades.get(trade_id, {}).get("leverage") or 1),
                    "margin": float(self.trades.get(trade_id, {}).get("margin") or 0.0),
                    "notional": float(self.trades.get(trade_id, {}).get("notional") or float(entry_price * size)),
                    "synced_from_exchange": True,
                    "unrealized_pnl_ex": float(unreal_pnl_ex) if isinstance(unreal_pnl_ex, (int, float)) else None,
                }

            # Close OPEN trades that have no matching on-exchange position.
            exch_coins = set(exch_by_coin.keys())
            for tid, t in list(self.trades.items()):
                try:
                    if str(t.get("status", "")).upper() != "OPEN":
                        continue
                    coin = str(t.get("coin") or "")
                    coin_norm = str(coin or "").strip().upper()
                    if not coin_norm or coin_norm in exch_coins:
                        continue

                    miss = self._live_missing_exch_pos.get(str(coin_norm)) or {"first_missing_ts": now, "misses": 0}
                    miss["misses"] = int(miss.get("misses") or 0) + 1
                    miss.setdefault("first_missing_ts", now)
                    self._live_missing_exch_pos[str(coin_norm)] = miss
                    elapsed = float(now) - float(miss.get("first_missing_ts") or now)
                    if int(miss["misses"]) < 2 or elapsed < 15.0:
                        continue

                    # Double-check once before closing.
                    try:
                        if self._live is not None and abs(float(self._live.get_position_size(str(coin_norm)) or 0.0)) > 0.0:
                            self._live_missing_exch_pos.pop(str(coin_norm), None)
                            continue
                    except Exception:
                        continue

                    self.trades[tid].update(
                        {
                            "closed_at": self._now_iso(),
                            "status": "CLOSED",
                            "reason": "EXCHANGE_SYNC_CLOSED",
                            "exit_price": float(self.api.get_current_price(coin_norm) or float(t.get("entry_price", 0.0) or 0.0)),
                            "pnl": None,
                        }
                    )
                    # Trade may not have PnL yet; write to history once PnL is populated.
                    self._maybe_write_closed_trade_to_history(str(tid))
                except Exception:
                    continue

    def _refresh_recent_closed_pnl_from_exchange(self) -> None:
        """Best-effort reconciliation of realized PnL using Hyperliquid fill `closedPnl`.

        Primary path uses `exit_oid` (bot-submitted market_close). For trades closed by exchange
        triggers (TP/SL) where we do not have an `exit_oid`, fall back to summing `closedPnl`
        for that coin over a conservative open→close time window.
        """
        if Config.PAPER_TRADING or (self._live is None):
            return

        now = time.time()
        if (now - float(self._last_live_pnl_refresh_ts or 0.0)) < 15.0:
            return
        self._last_live_pnl_refresh_ts = now

        with self._lock:
            trades = list(self.trades.values())

        # Newest-first.
        trades.sort(key=lambda t: str(t.get("closed_at") or ""), reverse=True)
        checked = 0
        for t in trades:
            if checked >= 10:
                break
            try:
                if str(t.get("status", "")).upper() != "CLOSED":
                    continue
                coin = str(t.get("coin") or "")
                if not coin:
                    continue

                exit_oid = t.get("exit_oid")
                pnl_source = str(t.get("pnl_source") or "")
                if pnl_source in {"exchange_closedPnl_oid", "exchange_closedPnl_coin"}:
                    continue
                # Only try to refresh for recent closes.
                closed_ms = t.get("closed_ms")
                if not isinstance(closed_ms, int):
                    closed_ms = self._iso_to_ms(str(t.get("closed_at") or ""))
                now_ms = int(time.time() * 1000)
                if not isinstance(closed_ms, int):
                    closed_ms = now_ms
                # Allow backfill for older closes (TP/SL-triggered closes often need a later refresh
                # after restart). Keep the query window tight per trade so this remains lightweight.
                if (now_ms - int(closed_ms)) > 24 * 60 * 60_000:
                    continue

                checked += 1

                pnl_ex: float | None = None
                pnl_source_to_set: str | None = None
                if exit_oid is not None:
                    pnl_ex = self._live.fetch_closed_pnl_for_oid(
                        oid=int(exit_oid),
                        start_time_ms=int(closed_ms) - 120_000,
                        end_time_ms=int(closed_ms) + 300_000,
                    )
                    pnl_source_to_set = "exchange_closedPnl_oid" if pnl_ex is not None else None
                else:
                    opened_ms = t.get("opened_ms")
                    if not isinstance(opened_ms, int):
                        opened_ms = self._iso_to_ms(str(t.get("opened_at") or ""))
                    if not isinstance(opened_ms, int):
                        opened_ms = int(closed_ms) - 30 * 60_000
                    start_ms = max(int(opened_ms), int(closed_ms) - 30 * 60_000)
                    end_ms = int(closed_ms) + 5 * 60_000
                    pnl_coin, oids = self._live.fetch_closed_pnl_for_coin(
                        coin=str(coin),
                        start_time_ms=int(start_ms),
                        end_time_ms=int(end_ms),
                    )
                    pnl_ex = pnl_coin
                    pnl_source_to_set = "exchange_closedPnl_coin" if pnl_ex is not None else None

                # If we couldn't fetch exchange truth, fall back to a simple price-based estimate
                # so the JSON reports wins/losses instead of leaving pnl=null forever.
                if pnl_ex is None:
                    try:
                        side = str(t.get("side") or "")
                        entry_px = float(t.get("entry_price") or 0.0)
                        exit_px = float(t.get("exit_price") or 0.0)
                        sz = float(t.get("size") or 0.0)
                        if entry_px > 0.0 and exit_px > 0.0 and sz > 0.0 and side in {"long", "short"}:
                            pnl_ex = (exit_px - entry_px) * sz if side == "long" else (entry_px - exit_px) * sz
                            pnl_source_to_set = "bot_px_estimate"
                    except Exception:
                        pnl_ex = None
                        pnl_source_to_set = None

                if pnl_ex is None:
                    continue

                old_pnl = t.get("pnl")
                old_pnl_f = float(old_pnl) if isinstance(old_pnl, (int, float)) else None
                pnl_ex_f = float(pnl_ex)

                # Adjust counters if the sign bucket changes.
                def _bucket(x: float) -> str:
                    return "W" if x >= 0 else "L"

                with self._lock:
                    trade_id = str(t.get("trade_id") or "")
                    # Find the canonical trade dict to update.
                    td = None
                    if trade_id and trade_id in self.trades:
                        td = self.trades[trade_id]
                    else:
                        # Fallback: update by object identity if possible.
                        td = t

                    if old_pnl_f is not None:
                        self._realized_pnl += float(pnl_ex_f - old_pnl_f)
                        if _bucket(old_pnl_f) != _bucket(pnl_ex_f):
                            if pnl_ex_f >= 0:
                                self._wins += 1
                                self._losses = max(0, int(self._losses) - 1)
                            else:
                                self._losses += 1
                                self._wins = max(0, int(self._wins) - 1)
                    else:
                        # No previous PnL counted; count it now.
                        self._realized_pnl += float(pnl_ex_f)
                        if not bool(td.get("exit_counted", False)):
                            self._exits += 1
                            td["exit_counted"] = True
                        if pnl_ex_f >= 0:
                            self._wins += 1
                        else:
                            self._losses += 1

                    td["pnl"] = float(pnl_ex_f)
                    td["pnl_source"] = str(pnl_source_to_set or "exchange_closedPnl_oid")
                    td["pnl_refreshed_at"] = self._now_iso()

                    # If we just populated PnL for a CLOSED trade, persist it to trade_history.json.
                    try:
                        if trade_id:
                            self._maybe_write_closed_trade_to_history(str(trade_id))
                    except Exception:
                        pass
            except Exception:
                continue

    def build_trades_only_snapshot(self) -> dict[str, Any]:
        """Trades-only JSON payload (all trades in this runtime, not truncated)."""
        with self._lock:
            trades_copy = list(self.trades.values())

        # Keep order stable/readable.
        trades_copy.sort(key=lambda t: str(t.get("opened_at", "")))

        return {
            "schema_version": 1,
            "generated_at": self._now_iso(),
            "mode": "paper" if Config.PAPER_TRADING else "live",
            "trades": trades_copy,
        }

    def build_status_snapshot(self) -> dict[str, Any]:
        def _safe_float(x: Any, default: float = 0.0) -> float:
            try:
                if x is None:
                    return float(default)
                return float(x)
            except Exception:
                return float(default)

        def _safe_int(x: Any, default: int = 0) -> int:
            try:
                if x is None:
                    return int(default)
                return int(x)
            except Exception:
                return int(default)

        with self._lock:
            positions_copy = {k: dict(v) for k, v in self.positions.items()}
            cash = float(self.cash or 0.0) if Config.PAPER_TRADING else 0.0
            margin_in_use = float(self.margin_in_use or 0.0) if Config.PAPER_TRADING else 0.0
            live_cash_available: float | None = None
            live_margin_used: float | None = None
            live_equity: float | None = None
            if (not Config.PAPER_TRADING) and (self._live is not None):
                try:
                    fs = self._live.fetch_funds_summary()
                    live_equity = _safe_float(fs.get("equity"), 0.0)
                    balance = float(live_equity)
                    live_cash_available = fs.get("cash_available") if isinstance(fs.get("cash_available"), (int, float)) else None
                    live_margin_used = fs.get("margin_used") if isinstance(fs.get("margin_used"), (int, float)) else None
                except Exception:
                    balance = float(self.get_account_equity())
            else:
                balance = (cash + margin_in_use) if Config.PAPER_TRADING else float(self.get_account_equity())
            realized_pnl = float(self._realized_pnl)
            wins = int(self._wins)
            losses = int(self._losses)
            entries = int(self._entries)
            exits = int(self._exits)
            trades_by_id = {str(t.get("trade_id") or ""): dict(t) for t in self.trades.values() if isinstance(t, dict)}

        open_positions: list[dict[str, Any]] = []
        total_upnl = 0.0
        for coin, pos in positions_copy.items():
            try:
                px = self.api.get_current_price(coin)
                if px is None:
                    px = _safe_float(pos.get("entry_price"), 0.0)
                side = str(pos.get("side"))
                entry = _safe_float(pos.get("entry_price"), 0.0)
                size = _safe_float(pos.get("size"), 0.0)
                tp = _safe_float(pos.get("tp_price"), 0.0)
                sl = _safe_float(pos.get("sl_price"), 0.0)
                leverage = _safe_int(pos.get("leverage", 1) or 1, 1)
                margin = _safe_float(pos.get("margin", 0.0) or 0.0, 0.0)
                notional = _safe_float(pos.get("notional", entry * size) or 0.0, 0.0)
                upnl_ex = pos.get("unrealized_pnl_ex")
                upnl = float(upnl_ex) if isinstance(upnl_ex, (int, float)) else ((px - entry) * size if side == "long" else (entry - px) * size)
                total_upnl += float(upnl)
                upnl_pct = (upnl / balance * 100.0) if balance > 0 else 0.0
                tid = str(pos.get("trade_id", ""))
                tmeta = trades_by_id.get(tid) if tid else None
                open_positions.append(
                    {
                        "coin": coin,
                        "side": side,
                        "trade_id": tid,
                        "opened_at": str((tmeta or {}).get("opened_at") or ""),
                        "entry_price": entry,
                        "size": size,
                        "tp_price": tp,
                        "sl_price": sl,
                        "fallback_watch": bool(pos.get("fallback_watch", False)),
                        "leverage": int(leverage),
                        "margin": float(margin),
                        "notional": float(notional),
                        "mark_price": float(px),
                        "unrealized_pnl": float(upnl),
                        "unrealized_pnl_pct": float(upnl_pct),
                        "pnl_status": self._pnl_label(float(upnl)),
                        "status": "OPEN",
                    }
                )
            except Exception:
                open_positions.append({"coin": coin, **pos})

        equity = (balance + float(total_upnl)) if Config.PAPER_TRADING else balance

        # In live mode, counters are runtime/session scoped and can be zero after restart even
        # while positions are open. Ensure `entries` never under-reports current open positions.
        entries_out = int(entries)
        if not Config.PAPER_TRADING:
            try:
                entries_out = max(int(entries_out), int(len(open_positions)))
            except Exception:
                pass

        cash_av = float(cash) if Config.PAPER_TRADING else (float(live_cash_available) if live_cash_available is not None else None)
        margin_used = float(margin_in_use) if Config.PAPER_TRADING else (float(live_margin_used) if live_margin_used is not None else None)
        withdrawable = cash_av
        free_equity_approx = (
            float(cash)
            if Config.PAPER_TRADING
            else (
                (float(live_equity) - float(live_margin_used))
                if (isinstance(live_equity, (int, float)) and isinstance(live_margin_used, (int, float)))
                else None
            )
        )

        # Compact, live-focused schema.
        return {
            "schema_version": 1,
            "generated_at": self._now_iso(),
            "mode": "paper" if Config.PAPER_TRADING else "live",
            "config": {
                "candle_interval": Config.CANDLE_INTERVAL,
                "only_closed_candles": bool(Config.ONLY_CLOSED_CANDLES),
                "scan_seconds": float(Config.SCAN_SECONDS),
                "report_seconds": float(Config.REPORT_SECONDS),
                "rsi_period": int(Config.RSI_PERIOD),
                "rsi_entry_threshold": float(Config.RSI_ENTRY_THRESHOLD),
                "rsi_short_threshold": float(Config.RSI_SHORT_THRESHOLD),
                "risk_percent": float(Config.RISK_PERCENT),
                "tp_percent": float(Config.TP_PERCENT),
                "sl_percent": float(Config.SL_PERCENT),
                "use_atr_tpsl": bool(getattr(Config, "USE_ATR_TPSL", False)),
                "atr_period": int(getattr(Config, "ATR_PERIOD", 14)),
                "atr_sl_mult": float(getattr(Config, "ATR_SL_MULT", 1.5)),
                "atr_tp_mult": float(getattr(Config, "ATR_TP_MULT", 3.0)),
                "live_margin_per_trade_pct": float(getattr(Config, "LIVE_MARGIN_PER_TRADE_PCT", 0.0)) * 100.0,
                "live_min_cash_available": float(getattr(Config, "LIVE_MIN_CASH_AVAILABLE", 0.0)),
                "live_use_max_leverage": bool(getattr(Config, "LIVE_USE_MAX_LEVERAGE", True)),
                "live_max_leverage_cap": int(getattr(Config, "LIVE_MAX_LEVERAGE_CAP", 25)),
                "live_leverage_type": str(getattr(Config, "LIVE_LEVERAGE_TYPE", "isolated")),
            },
            "entries": int(entries_out),
            "exits": int(exits),
            "wins": int(wins),
            "losses": int(losses),
            "equity": float(equity),
            "realized_pnl": float(realized_pnl),
            "unrealized_pnl": float(total_upnl),
            "funds": {
                "cash_available": cash_av,
                "withdrawable": withdrawable,
                "total_margin_used": margin_used,
                "margin_in_use": margin_used,
                "free_equity_approx": free_equity_approx,
                "balance_ex_unrealized": float(balance),
                "equity_including_unrealized": float(equity),
                "can_open_new_positions": (
                    bool(float(cash) >= float(getattr(Config, "PAPER_MIN_MARGIN", 0.0)))
                    if Config.PAPER_TRADING
                    else bool((cash_av is not None) and (float(cash_av) >= float(getattr(Config, "LIVE_MIN_CASH_AVAILABLE", 10.0))))
                ),
            },
            "open_positions": open_positions,
        }

    def log_30m_summary(self) -> None:
        """One-line summary every 30 minutes: trades, wins, losses, PnL, available cash."""
        try:
            equity = self.get_account_equity()
            with self._lock:
                wins = self._wins
                losses = self._losses
                entries = self._entries
                exits = self._exits
                rpnl = self._realized_pnl
                open_count = len(self.positions)
            total_closed = wins + losses
            self.logger.info(
                f"[30m] trades={entries} closed={total_closed} wins={wins} losses={losses} "
                f"PnL={rpnl:+.2f} open={open_count} equity={equity:.2f}"
            )
        except Exception as e:
            self.logger.warning(f"[30m] summary failed (safe skip): {e}")

    def log_12h_report(self) -> None:
        """Logs a periodic summary of trades, PnL, and open positions."""
        try:
            snapshot = self.build_status_snapshot()
        except Exception as e:
            self.logger.warning(f"[REPORT] snapshot build failed (safe skip): {e}")
            return

        open_positions = snapshot.get("open_positions", []) or []
        self.logger.info(
            f"[REPORT] equity={snapshot.get('equity', 0.0):.2f} realizedPnL={snapshot.get('realized_pnl', 0.0):+.2f} "
            f"entries={snapshot.get('entries', 0)} exits={snapshot.get('exits', 0)} wins={snapshot.get('wins', 0)} losses={snapshot.get('losses', 0)} "
            f"open={len(open_positions)}"
        )

        # Print open positions (compact)
        for p in open_positions:
            self.logger.info(
                f"[REPORT POSITION] {p.get('coin')} {str(p.get('side', '')).upper()} entry={float(p.get('entry_price', 0.0)):.4f} "
                f"px={float(p.get('mark_price', 0.0)):.4f} size={float(p.get('size', 0.0)):.6f} "
                f"uPnL={float(p.get('unrealized_pnl', 0.0)):+.2f} ({float(p.get('unrealized_pnl_pct', 0.0)):+.2f}%)"
            )

        # Closed trade history is now persisted in trade_history.json.

    # Indicators
    @staticmethod
    def rsi(close: pd.Series, period: int = Config.RSI_PERIOD) -> pd.Series:
        """Wilder's RSI (matches TradingView / industry standard)."""
        delta = close.diff()
        gain = delta.where(delta > 0, 0.0)
        loss = -delta.where(delta < 0, 0.0)
        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))
        return rsi

    @staticmethod
    def mfi(df: pd.DataFrame, period: int = 14) -> pd.Series:
        """Money Flow Index — volume-weighted RSI.

        Uses typical price * volume to measure buying vs selling pressure.
        Range 0-100.  <=20 oversold, >=80 overbought.
        """
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        close = df["close"].astype(float)
        volume = df["volume"].astype(float)

        tp = (high + low + close) / 3.0
        raw_mf = tp * volume
        delta_tp = tp.diff()

        pos_mf = raw_mf.where(delta_tp > 0, 0.0)
        neg_mf = raw_mf.where(delta_tp <= 0, 0.0)

        pos_sum = pos_mf.rolling(window=period).sum()
        neg_sum = neg_mf.rolling(window=period).sum()

        mfi = 100.0 - (100.0 / (1.0 + pos_sum / neg_sum.replace(0, np.nan)))
        return mfi

    @staticmethod
    def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        close = df["close"].astype(float)
        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low).abs(),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        return tr.rolling(window=period).mean()

    def _latest_closed_index(self, df: pd.DataFrame, interval: str) -> int | None:
        if df is None or df.empty:
            return None
        if len(df) < 2:
            return -1
        if not Config.ONLY_CLOSED_CANDLES:
            return -1

        try:
            last_ts = int(df.iloc[-1]["timestamp"])
        except Exception:
            return -1

        # Candle "timestamp" is the candle start time (ms).
        # Consider it closed only after start + interval_ms <= now.
        now_ms = int(time.time() * 1000)

        interval_s = interval.strip().lower()
        if interval_s.endswith("m"):
            ms = int(interval_s[:-1]) * 60_000
        elif interval_s.endswith("h"):
            ms = int(interval_s[:-1]) * 60 * 60_000
        elif interval_s.endswith("d"):
            ms = int(interval_s[:-1]) * 24 * 60 * 60_000
        else:
            ms = 0

        if ms > 0 and now_ms < (last_ts + ms):
            return -2
        return -1

    # ── Order book analysis ────────────────────────────────────

    @staticmethod
    def _analyze_book_side(bids: list, asks: list) -> dict:
        """Compute metrics from a list of bid/ask levels.

        Each level needs at least {px: float, sz: float}.
        Returns dict with mid_px, spread_bps, bid_depth_usd, ask_depth_usd,
        imbalance (0-1, >0.5 = bid-heavy), walls (top 3).
        """
        if not bids or not asks:
            return {}

        best_bid = bids[0]["px"]
        best_ask = asks[0]["px"]
        mid_px = (best_bid + best_ask) / 2.0
        spread = best_ask - best_bid
        spread_bps = (spread / mid_px * 10_000) if mid_px > 0 else 0.0

        # Depth within 0.1% of mid price
        depth_pct = 0.001
        bid_depth = sum(lv["px"] * lv["sz"] for lv in bids if lv["px"] >= mid_px * (1 - depth_pct))
        ask_depth = sum(lv["px"] * lv["sz"] for lv in asks if lv["px"] <= mid_px * (1 + depth_pct))

        # Full-book totals for imbalance
        total_bid_sz = sum(lv["sz"] for lv in bids)
        total_ask_sz = sum(lv["sz"] for lv in asks)
        total = total_bid_sz + total_ask_sz
        imbalance = total_bid_sz / total if total > 0 else 0.5

        # Wall detection: any level > 3× the average level size
        all_sizes = [lv["sz"] for lv in bids + asks]
        avg_sz = sum(all_sizes) / len(all_sizes) if all_sizes else 0
        wall_threshold = avg_sz * 3.0
        walls = []
        for lv in bids:
            if lv["sz"] >= wall_threshold and lv["sz"] > 0:
                walls.append({"side": "bid", "px": lv["px"], "sz": lv["sz"],
                              "usd": lv["px"] * lv["sz"]})
        for lv in asks:
            if lv["sz"] >= wall_threshold and lv["sz"] > 0:
                walls.append({"side": "ask", "px": lv["px"], "sz": lv["sz"],
                              "usd": lv["px"] * lv["sz"]})
        walls.sort(key=lambda w: w["usd"], reverse=True)

        return {
            "mid_px": mid_px,
            "spread_bps": spread_bps,
            "bid_depth_usd": bid_depth,
            "ask_depth_usd": ask_depth,
            "imbalance": imbalance,
            "walls": walls[:3],
        }

    def analyze_order_book(self, coin: str) -> dict:
        """Fetch both perp (Hyperliquid) and spot (Binance) L2 books.

        Uses live WS book levels when available, falls back to REST.
        Returns:
          {"perp": {metrics...}, "spot": {metrics...}, "divergence": str}
        """
        result: dict = {"perp": {}, "spot": {}, "divergence": "N/A"}
        ws_perp = False
        ws_spot = False

        # ── Try WS book data first (continuous, more accurate) ──
        ft = self._flow_tracker
        if ft is not None:
            book = ft.get_live_book(coin)
            perp_bk = book.get("perp", {})
            spot_bk = book.get("spot", {})
            if perp_bk.get("raw_bids") and perp_bk.get("raw_asks"):
                result["perp"] = self._analyze_book_side(
                    perp_bk["raw_bids"], perp_bk["raw_asks"])
                ws_perp = True
            if spot_bk.get("raw_bids") and spot_bk.get("raw_asks"):
                result["spot"] = self._analyze_book_side(
                    spot_bk["raw_bids"], spot_bk["raw_asks"])
                ws_spot = True

        # ── REST fallback ──
        if not ws_perp:
            try:
                perp_raw = self.api.fetch_l2_book(coin)
                result["perp"] = self._analyze_book_side(
                    perp_raw.get("bids", []), perp_raw.get("asks", []))
            except Exception as e:
                self.logger.warning(f"[BOOK] {coin} perp fetch failed: {e}")

        if not ws_spot:
            try:
                spot_raw = self.api.fetch_binance_spot_book(coin)
                result["spot"] = self._analyze_book_side(
                    spot_raw.get("bids", []), spot_raw.get("asks", []))
            except Exception as e:
                self.logger.warning(f"[BOOK] {coin} spot fetch failed: {e}")

        # ── Divergence signal ──
        perp = result["perp"]
        spot = result["spot"]
        if perp and spot:
            p_imb = perp["imbalance"]
            s_imb = spot["imbalance"]
            # Divergence: spot and perp books lean opposite ways
            if s_imb > 0.55 and p_imb < 0.45:
                result["divergence"] = "SPOT_BUY+PERP_SELL → bullish (smart money accumulating)"
            elif s_imb < 0.45 and p_imb > 0.55:
                result["divergence"] = "SPOT_SELL+PERP_BUY → bearish (distribution, long squeeze risk)"
            elif s_imb > 0.55 and p_imb > 0.55:
                result["divergence"] = "ALIGNED_BUY → strong bullish"
            elif s_imb < 0.45 and p_imb < 0.45:
                result["divergence"] = "ALIGNED_SELL → strong bearish"
            else:
                result["divergence"] = "neutral"

        return result

    @staticmethod
    def _fmt_book_metrics(label: str, ob: dict) -> str:
        """Format a single book (perp or spot) into a log string."""
        if not ob:
            return f"{label}: N/A"
        imb_pct = ob["imbalance"] * 100
        bias = "bid" if ob["imbalance"] > 0.55 else ("ask" if ob["imbalance"] < 0.45 else "bal")
        wall_str = "none"
        if ob.get("walls"):
            top = ob["walls"][0]
            side_lbl = "sup" if top["side"] == "bid" else "res"
            wall_str = f"${top['usd']:,.0f}({side_lbl})"
        return (
            f"{label}: {imb_pct:.0f}%{bias} "
            f"spread={ob['spread_bps']:.1f}bps "
            f"depth=${ob['bid_depth_usd']:,.0f}b/${ob['ask_depth_usd']:,.0f}a "
            f"wall={wall_str}"
        )

    # ── Phase 1: Rolling buffer, imbalance trend, depth delta, divergence duration ──

    def _store_snapshot(self, coin: str, ob: dict, rsi: float, mfi: float):
        """Store a book snapshot into the rolling 30-min buffer."""
        if coin not in self._book_history:
            self._book_history[coin] = deque(maxlen=6)

        perp = ob.get("perp", {})
        spot = ob.get("spot", {})
        entry = {
            "ts": time.time(),
            "perp_imb": perp.get("imbalance", 0.5) if perp else 0.5,
            "spot_imb": spot.get("imbalance", 0.5) if spot else 0.5,
            "perp_bid_depth": perp.get("bid_depth_usd", 0) if perp else 0,
            "perp_ask_depth": perp.get("ask_depth_usd", 0) if perp else 0,
            "spot_bid_depth": spot.get("bid_depth_usd", 0) if spot else 0,
            "spot_ask_depth": spot.get("ask_depth_usd", 0) if spot else 0,
            "divergence": ob.get("divergence", "N/A"),
            "perp_walls": perp.get("walls", []) if perp else [],
            "spot_walls": spot.get("walls", []) if spot else [],
            "perp_mid": perp.get("mid_px", 0) if perp else 0,
            "rsi": rsi,
            "mfi": mfi,
            "atr": 0.0,  # filled by caller if available
        }
        self._book_history[coin].append(entry)

        # Update divergence streak
        div_type = ob.get("divergence", "N/A")
        prev = self._div_streak.get(coin, ("", 0))
        if div_type == prev[0]:
            self._div_streak[coin] = (div_type, prev[1] + 1)
        else:
            self._div_streak[coin] = (div_type, 1)

    def _compute_imb_trend(self, coin: str) -> dict:
        """Compute 30-min imbalance trend from rolling buffer.

        Returns: {perp_trend, spot_trend, perp_trend_label, spot_trend_label}
        Trend is change in imbalance from oldest to newest reading.
        Positive = shifting toward buyers, Negative = shifting toward sellers.
        """
        buf = self._book_history.get(coin)
        if not buf or len(buf) < 2:
            return {"perp_trend": 0.0, "spot_trend": 0.0,
                    "perp_trend_label": "N/A", "spot_trend_label": "N/A"}

        oldest = buf[0]
        newest = buf[-1]
        p_trend = newest["perp_imb"] - oldest["perp_imb"]
        s_trend = newest["spot_imb"] - oldest["spot_imb"]

        def _label(t):
            if t > 0.05:
                return "↑buyers"
            elif t < -0.05:
                return "↓sellers"
            return "→flat"

        return {
            "perp_trend": p_trend,
            "spot_trend": s_trend,
            "perp_trend_label": _label(p_trend),
            "spot_trend_label": _label(s_trend),
        }

    def _compute_depth_delta(self, coin: str) -> dict:
        """Compare bid/ask depth now vs oldest snapshot in buffer.

        Returns: {perp_bid_delta, perp_ask_delta, spot_bid_delta, spot_ask_delta, summary}
        """
        buf = self._book_history.get(coin)
        if not buf or len(buf) < 2:
            return {"perp_bid_delta": 0, "perp_ask_delta": 0,
                    "spot_bid_delta": 0, "spot_ask_delta": 0, "summary": "N/A"}

        old = buf[0]
        new = buf[-1]
        pbd = new["perp_bid_depth"] - old["perp_bid_depth"]
        pad = new["perp_ask_depth"] - old["perp_ask_depth"]
        sbd = new["spot_bid_depth"] - old["spot_bid_depth"]
        sad = new["spot_ask_depth"] - old["spot_ask_depth"]

        # Net: positive = bids gaining relative to asks
        net_perp = pbd - pad
        net_spot = sbd - sad
        parts = []
        if abs(net_perp) > 100_000:
            parts.append(f"perp {'bid' if net_perp > 0 else 'ask'}+${abs(net_perp):,.0f}")
        if abs(net_spot) > 10_000:
            parts.append(f"spot {'bid' if net_spot > 0 else 'ask'}+${abs(net_spot):,.0f}")
        summary = ", ".join(parts) if parts else "stable"

        return {"perp_bid_delta": pbd, "perp_ask_delta": pad,
                "spot_bid_delta": sbd, "spot_ask_delta": sad, "summary": summary}

    def _get_div_streak(self, coin: str) -> tuple:
        """Return (divergence_type, consecutive_count)."""
        return self._div_streak.get(coin, ("N/A", 0))

    # ── Phase 2: Wall absorption detection ─────────────────────

    def _detect_wall_events(self, coin: str) -> list:
        """Compare walls from previous snapshot to current.

        Detects:
          - EATEN: wall gone + price moved through it → absorbed (strong signal)
          - RESPECTED: wall still present + price bounced → level holds
          - PULLED: wall gone + price didn't reach it → fake/spoofed

        Returns list of {event, side, price, usd, source} dicts.
        """
        buf = self._book_history.get(coin)
        if not buf or len(buf) < 2:
            return []

        prev = buf[-2]
        curr = buf[-1]
        events = []
        current_mid = curr.get("perp_mid", 0)
        if current_mid <= 0:
            return []

        for source in ("perp", "spot"):
            prev_walls = prev.get(f"{source}_walls", [])
            curr_walls = curr.get(f"{source}_walls", [])
            # Build set of current wall prices for quick lookup (within 0.05%)
            curr_wall_pxs = {w["px"] for w in curr_walls}

            for pw in prev_walls:
                px = pw["px"]
                usd = pw.get("usd", px * pw.get("sz", 0))
                side = pw["side"]  # "bid" or "ask"

                # Check if wall still exists (within 0.05% tolerance)
                still_exists = any(
                    abs(cp - px) / px < 0.0005 for cp in curr_wall_pxs
                ) if curr_wall_pxs else False

                if still_exists:
                    # Wall is still there → respected
                    events.append({
                        "event": "RESPECTED", "side": side, "px": px,
                        "usd": usd, "source": source,
                    })
                else:
                    # Wall disappeared — was it eaten or pulled?
                    if side == "ask" and current_mid >= px * 0.999:
                        # Price moved up to/past the ask wall → EATEN (bullish)
                        events.append({
                            "event": "EATEN", "side": side, "px": px,
                            "usd": usd, "source": source,
                        })
                    elif side == "bid" and current_mid <= px * 1.001:
                        # Price moved down to/past the bid wall → EATEN (bearish)
                        events.append({
                            "event": "EATEN", "side": side, "px": px,
                            "usd": usd, "source": source,
                        })
                    else:
                        # Wall gone but price didn't reach it → PULLED (fake)
                        events.append({
                            "event": "PULLED", "side": side, "px": px,
                            "usd": usd, "source": source,
                        })

        return events

    # ── Phase 3: Composite score ───────────────────────────────

    def _compute_composite_score(self, coin: str, rsi: float, mfi: float) -> dict:
        """Compute a single -100 to +100 score combining all signals.

        Positive = bullish, Negative = bearish.
        Components (weighted):
          Context layer (candles — update on 30m close):
          - RSI:             ±25 pts  (oversold=+25, overbought=-25, neutral=0)
          - MFI:             ±15 pts
          Snapshot layer (REST polls — update every 5 min):
          - Divergence:      ±20 pts  (perp/spot alignment + duration streak)
          - Wall events:     ±10 pts  (eaten buy wall=bearish, eaten sell wall=bullish)
          Real-time layer (WS — continuous):
          - CVD perp 5m:     ±20 pts  (net buy/sell volume delta from HL trades)
          - Spot CVD 5m:     ±10 pts  (Binance spot flow divergence)
          - Live book:       ±15 pts  (real-time perp book imbalance from WS depth)
          - Whale activity:  ±10 pts  (large trades directional bias)
        """
        score = 0.0
        breakdown = {}

        # ── RSI component (±25) ──
        if not np.isnan(rsi):
            # RSI 50 = neutral. RSI 30 = +25. RSI 70 = -25. Linear interpolation.
            rsi_score = (50.0 - rsi) / 20.0 * 25.0
            rsi_score = max(-25.0, min(25.0, rsi_score))
        else:
            rsi_score = 0.0

        # ── MFI component (±15) ──
        if not np.isnan(mfi):
            mfi_score = (50.0 - mfi) / 20.0 * 15.0
            mfi_score = max(-15.0, min(15.0, mfi_score))
        else:
            mfi_score = 0.0

        # ── Trend-awareness: dampen RSI/MFI when they fight a strong price trend ──
        # During strong trends, RSI/MFI naturally hit extremes (70-80+) which
        # produces counter-trend signals.  This dampens those misleading
        # oscillator readings while preserving full weight during ranging markets.
        trend_dampening = 1.0
        price_trend_pct = 0.0
        buf = self._book_history.get(coin)
        if buf and len(buf) >= 3:
            oldest_px = buf[0].get("perp_mid", 0)
            newest_px = buf[-1].get("perp_mid", 0)
            if oldest_px > 0 and newest_px > 0:
                price_trend_pct = (newest_px - oldest_px) / oldest_px * 100
                # trend_strength: 0 at ≤0.15%, ramps linearly to 1.0 at ≥0.80%
                trend_strength = min(1.0, max(0.0, (abs(price_trend_pct) - 0.15) / 0.65))
                # Dampen only when oscillators oppose the price trend
                oscillator_signal = rsi_score + mfi_score
                fights_trend = (price_trend_pct > 0 and oscillator_signal < 0) or \
                               (price_trend_pct < 0 and oscillator_signal > 0)
                if fights_trend and trend_strength > 0:
                    trend_dampening = 1.0 - trend_strength * 0.6  # max 60% reduction

        rsi_score *= trend_dampening
        mfi_score *= trend_dampening

        score += rsi_score
        breakdown["rsi"] = rsi_score
        score += mfi_score
        breakdown["mfi"] = mfi_score
        breakdown["trend_adj"] = trend_dampening
        breakdown["price_trend_pct"] = price_trend_pct

        # (REST imbalance trends removed — superseded by live WS CVD + book)

        # ── Divergence component (±20) ──
        div_type, div_count = self._get_div_streak(coin)
        div_score = 0.0
        if "ALIGNED_BUY" in div_type:
            div_score = 15.0
        elif "ALIGNED_SELL" in div_type:
            div_score = -15.0
        elif "SPOT_BUY" in div_type:
            div_score = 10.0   # spot buying, perp selling → lean bullish
        elif "SPOT_SELL" in div_type:
            div_score = -10.0  # spot selling, perp buying → lean bearish
        # Duration bonus: +1 per consecutive reading (max ±5 extra)
        duration_bonus = min(5.0, max(0, div_count - 1)) * (1.0 if div_score >= 0 else -1.0)
        div_score += duration_bonus
        div_score = max(-20.0, min(20.0, div_score))
        score += div_score
        breakdown["divergence"] = div_score
        breakdown["div_streak"] = div_count

        # ── Wall events component (±10) ──
        wall_events = self._detect_wall_events(coin)
        wall_score = 0.0
        for ev in wall_events:
            if ev["event"] == "EATEN":
                if ev["side"] == "ask":  # sell wall eaten → bullish
                    wall_score += 5.0
                else:                     # buy wall eaten → bearish
                    wall_score -= 5.0
            elif ev["event"] == "PULLED":
                if ev["side"] == "ask":  # fake sell wall removed → slightly bearish (was bluff)
                    wall_score -= 2.0
                else:                     # fake buy wall removed → slightly bullish
                    wall_score += 2.0
            # RESPECTED walls don't change score (they're holding)
        wall_score = max(-10.0, min(10.0, wall_score))
        score += wall_score
        breakdown["walls"] = wall_score
        breakdown["wall_events"] = wall_events

        # ── Real-time flow components (WS — primary signal layer) ──
        flow_score = 0.0
        cvd_score = 0.0
        spot_cvd_score = 0.0
        whale_score = 0.0
        live_book_score = 0.0
        ft = self._flow_tracker
        if ft is not None:
            flow = ft.get_flow_snapshot(coin)

            # CVD perp component (±20): net buy/sell pressure from HL perp trades
            buy_v = flow.get("perp_buy_vol_5m", 0)
            sell_v = flow.get("perp_sell_vol_5m", 0)
            total_v = buy_v + sell_v
            if total_v > 0:
                cvd_ratio = flow.get("perp_cvd_5m", 0) / total_v  # -1 to +1
                cvd_score = cvd_ratio * 20.0
                cvd_score = max(-20.0, min(20.0, cvd_score))
            flow_score += cvd_score

            # Spot CVD component (±10): Binance spot flow divergence
            spot_cvd = flow.get("spot_cvd_5m", 0)
            spot_bv = flow.get("spot_buy_vol_5m", 0) if "spot_buy_vol_5m" in flow else 0
            spot_sv = flow.get("spot_sell_vol_5m", 0) if "spot_sell_vol_5m" in flow else 0
            spot_total = spot_bv + spot_sv
            if spot_total > 0:
                spot_cvd_ratio = spot_cvd / spot_total
                spot_cvd_score = spot_cvd_ratio * 10.0
                spot_cvd_score = max(-10.0, min(10.0, spot_cvd_score))
            flow_score += spot_cvd_score

            # Live book component (±15): real-time perp imbalance from WS depth
            live_imb = flow.get("perp_live_imb", 0.5)
            live_book_score = (live_imb - 0.5) * 2.0 * 15.0  # 0.5=0, 0.75=+7.5, 1.0=+15
            live_book_score = max(-15.0, min(15.0, live_book_score))
            flow_score += live_book_score

            # Whale component (±10): net whale directional bias
            w_buys = flow.get("whale_buys_5m", 0)
            w_sells = flow.get("whale_sells_5m", 0)
            if w_buys + w_sells > 0:
                whale_score = 5.0 * (w_buys - w_sells)
                whale_score = max(-10.0, min(10.0, whale_score))
            flow_score += whale_score

            breakdown["flow_snapshot"] = flow

        score += flow_score
        breakdown["cvd"] = cvd_score
        breakdown["spot_cvd"] = spot_cvd_score
        breakdown["whale"] = whale_score
        breakdown["live_book"] = live_book_score

        score = max(-100.0, min(100.0, score))
        breakdown["total"] = score

        # Label  (tiered: EXTREME > HIGH > MODERATE > LEAN > NEUTRAL)
        abs_score = abs(score)
        if abs_score >= 80:
            tier = "EXTREME"
        elif abs_score >= 70:
            tier = "HIGH"
        elif abs_score >= 50:
            tier = "MODERATE"
        elif abs_score >= 10:
            tier = "LEAN"
        else:
            tier = None

        if tier:
            direction = "BULLISH" if score > 0 else "BEARISH"
            breakdown["label"] = f"{tier} {direction}"
        else:
            breakdown["label"] = "NEUTRAL"

        self._last_composite_score[coin] = score
        return breakdown

    def _notify_composite_alert(self, coin: str, comp: dict, price: float,
                                  rsi: float = float('nan'), atr: float = 0.0):
        """Send a Windows toast when composite score is HIGH/EXTREME and RSI agrees.

        Requirements to fire:
          1. |score| >= 70  (HIGH or EXTREME tier)
          2. RSI convergence: RSI < 35 for bullish  OR  RSI > 65 for bearish
          3. Volatility gate: ATR not expanding >50% vs rolling avg
          4. 30-min cooldown per coin
        """
        score = comp.get("total", 0)

        # ── Gate 1: score threshold (raised from 50 → 70) ──
        if abs(score) < 70:
            return

        # ── Gate 2: RSI must agree with score direction ──
        if not np.isnan(rsi):
            if score > 0 and rsi > 35:   # bullish score but RSI not oversold
                return
            if score < 0 and rsi < 65:   # bearish score but RSI not overbought
                return
        # If RSI is NaN, skip this gate (don't block on missing data)

        # ── Gate 3: volatility gate — suppress during ATR blow-ups ──
        if atr > 0:
            buf = self._book_history.get(coin)
            if buf and len(buf) >= 3:
                atr_values = [e.get("atr", 0) for e in buf if e.get("atr", 0) > 0]
                if atr_values:
                    avg_atr = sum(atr_values) / len(atr_values)
                    if avg_atr > 0 and atr > avg_atr * 1.5:
                        return  # ATR expanding >50% — breakout zone, suppress

        # ── Gate 4: cooldown ──
        now = time.time()
        last = self._composite_alert_cooldown.get(coin, 0.0)
        if now - last < 1800:  # 30 min cooldown
            return
        self._composite_alert_cooldown[coin] = now

        if not _has_winotify:
            return

        label = comp.get("label", "")
        direction = "⬆ BULLISH" if score > 0 else "⬇ BEARISH"
        title = f"Composite: {coin} {direction} ({score:+.0f})"
        lines = [
            f"${price:,.2f} | {label}",
            f"RSI={comp.get('rsi', 0):+.0f} MFI={comp.get('mfi', 0):+.0f} "
            f"P-trend={comp.get('perp_trend', 0):+.0f} S-trend={comp.get('spot_trend', 0):+.0f}",
            f"Div={comp.get('divergence', 0):+.0f}(x{comp.get('div_streak', 0)}) "
            f"Walls={comp.get('walls', 0):+.0f} "
            f"CVD={comp.get('cvd', 0):+.0f} sCVD={comp.get('spot_cvd', 0):+.0f} "
            f"Whale={comp.get('whale', 0):+.0f}",
        ]
        msg = "\n".join(lines)
        try:
            toast = _WinNotify(
                app_id="HyperliquidBot",
                title=title,
                msg=msg,
                duration="long",
            )
            toast.set_audio(audio.Default, loop=False)
            toast.show()
        except Exception as e:
            self.logger.debug(f"Composite toast failed: {e}")

    # ── Fast flow signal check (runs every 30s, independent of 5-min book poll) ──
    _flow_alert_cooldown: Dict[str, float] = {}  # coin -> last flow alert ts

    def check_flow_signals(self):
        """Lightweight 30-second check: recompute composite score using live flow data.

        Uses cached RSI/MFI from candle data + stale book-history components + live
        flow from WS.  Fires a toast when thresholds are met, sharing the same
        cooldown as the 5-min composite alert so alerts aren't duplicated.
        """
        ft = self._flow_tracker
        if ft is None:
            return

        for coin in Config.COINS:
            try:
                # Quick check: is there meaningful flow data yet?
                flow = ft.get_flow_snapshot(coin)
                if flow.get("perp_trade_count_5m", 0) < 5:
                    continue  # not enough data

                # Get latest RSI / MFI / ATR from cached candle data.
                df = self.api.get_candles_15m(coin)
                rsi_val = float('nan')
                mfi_val = float('nan')
                atr_val = 0.0
                close_px = 0.0
                if df is not None and len(df) > Config.RSI_PERIOD + 5:
                    _signal, _score, ind = self.generate_signal(df, coin=coin)
                    if ind:
                        rsi_val = ind.get("rsi", float('nan'))
                        mfi_val = ind.get("mfi", float('nan'))
                        atr_val = ind.get("atr", 0.0)
                        close_px = ind.get("close", 0.0)

                # Recompute composite score (book-history components use last
                # stored snapshot which is at most 5 min stale — acceptable).
                comp = self._compute_composite_score(coin, rsi_val, mfi_val)

                # Delegate to the same alert gate (respects shared cooldown).
                self._notify_composite_alert(coin, comp, close_px,
                                             rsi=rsi_val, atr=atr_val)
            except Exception as e:
                self.logger.debug(f"Flow signal check error for {coin}: {e}")

    def log_order_book_summary(self):
        """Log perp + spot order book, RSI, MFI, trends, walls, and composite score. Every 5 min."""
        sep = "═" * 72
        self.logger.info(sep)
        for coin in Config.COINS:
            try:
                # ── RSI / MFI from cached candle data ──
                df = self.api.get_candles_15m(coin)
                rsi_val = float('nan')
                mfi_val = float('nan')
                signal_str = "NONE"
                close_px = 0.0
                if df is not None and len(df) > Config.RSI_PERIOD + 5:
                    signal, score, ind = self.generate_signal(df)
                    if ind:
                        rsi_val = ind.get("rsi", float('nan'))
                        mfi_val = ind.get("mfi", float('nan'))
                        close_px = ind.get("close", 0.0)
                        signal_str = signal.upper() if signal else "NONE"
                rsi_str = f"RSI={rsi_val:.1f}" if not np.isnan(rsi_val) else "RSI=N/A"
                mfi_str = f"MFI={mfi_val:.1f}" if not np.isnan(mfi_val) else "MFI=N/A"
                # self.logger.info(
                #     f"[5MIN] {coin}  ${close_px:,.2f}  {rsi_str}  {mfi_str}  signal={signal_str}"
                # )

                # ── Order book (perp + spot) ──
                ob = self.analyze_order_book(coin)
                perp_line = self._fmt_book_metrics("PERP", ob.get("perp", {}))
                spot_line = self._fmt_book_metrics("SPOT", ob.get("spot", {}))
                div = ob.get("divergence", "N/A")
                # self.logger.info(f"[BOOK] {coin}  {perp_line}")
                # self.logger.info(f"[BOOK] {coin}  {spot_line}")
                # self.logger.info(f"[BOOK] {coin}  DIVERGENCE: {div}")

                # ── Store snapshot (Phase 1) ──
                self._store_snapshot(coin, ob, rsi_val, mfi_val)
                # Patch ATR into the snapshot we just stored
                atr_val = ind.get("atr", 0.0) if ind else 0.0
                buf = self._book_history.get(coin)
                if buf and buf[-1].get("atr", 0.0) == 0.0 and atr_val > 0:
                    buf[-1]["atr"] = atr_val

                # ── Imbalance trend (Phase 1) ──
                trend = self._compute_imb_trend(coin)
                div_type, div_count = self._get_div_streak(coin)
                # self.logger.info(
                #     f"[TREND] {coin}  perp_imb={trend['perp_trend_label']}({trend['perp_trend']:+.2f}) "
                #     f"spot_imb={trend['spot_trend_label']}({trend['spot_trend']:+.2f}) "
                #     f"div_streak={div_type}(x{div_count})"
                # )

                # ── Depth delta (Phase 1) ──
                dd = self._compute_depth_delta(coin)
                # self.logger.info(f"[DEPTH] {coin}  30m_delta: {dd['summary']}")

                # ── Wall events (Phase 2) ──
                wall_events = self._detect_wall_events(coin)
                for ev in wall_events:
                    label = "support" if ev["side"] == "bid" else "resistance"
                    # self.logger.info(
                    #     f"[WALL] {coin}  {ev['event']} {label} ${ev['usd']:,.0f}@{ev['px']:,.2f} ({ev['source']})"
                    # )
                    pass
                if not wall_events:
                    buf = self._book_history.get(coin)
                    if buf and len(buf) >= 2:
                        pass  # self.logger.info(f"[WALL] {coin}  no wall changes")

                # ── Composite score (Phase 3) ──
                comp = self._compute_composite_score(coin, rsi_val, mfi_val)
                trend_adj_str = ""
                if comp.get("trend_adj", 1.0) < 1.0:
                    trend_adj_str = (
                        f"  trend_adj={comp['trend_adj']:.0%}"
                        f" (price {comp['price_trend_pct']:+.2f}%)"
                    )
                # self.logger.info(
                #     f"[SCORE] {coin}  {comp['total']:+.0f}/100 {comp['label']}  "
                #     f"(rsi={comp['rsi']:+.0f} mfi={comp['mfi']:+.0f} "
                #     f"div={comp['divergence']:+.0f} walls={comp['walls']:+.0f} "
                #     f"cvd={comp.get('cvd', 0):+.0f} s_cvd={comp.get('spot_cvd', 0):+.0f} "
                #     f"lb={comp.get('live_book', 0):+.0f} whale={comp.get('whale', 0):+.0f}){trend_adj_str}"
                # )

                # ── Real-time flow summary (Phase 2 WS) ──
                ft = self._flow_tracker
                if ft is not None:
                    flow = ft.get_flow_snapshot(coin)
                    tc = flow.get("perp_trade_count_5m", 0)
                    buf_sz = flow.get("perp_buf_size", 0)
                    if tc > 0:
                        cvd_5 = flow.get("perp_cvd_5m", 0)
                        bv = flow.get("perp_buy_vol_5m", 0)
                        sv = flow.get("perp_sell_vol_5m", 0)
                        s_cvd = flow.get("spot_cvd_5m", 0)
                        wb = flow.get("whale_buys_5m", 0)
                        ws_ = flow.get("whale_sells_5m", 0)
                        nw = flow.get("net_whale_usd", 0)
                        pi = flow.get("perp_live_imb", 0.5)
                        si = flow.get("spot_live_imb", 0.5)
                        # self.logger.info(
                        #     f"[FLOW] {coin}  perp_CVD=${cvd_5:+,.0f} "
                        #     f"(buy=${bv:,.0f} sell=${sv:,.0f} n={tc}/{buf_sz}) "
                        #     f"spot_CVD=${s_cvd:+,.0f} "
                        #     f"whales={wb}b/{ws_}s net=${nw:+,.0f} "
                        #     f"live_imb=P{pi:.0%}/S{si:.0%}"
                        # )
                        pass
                    else:
                        pass
                        # self.logger.info(
                        #     f"[FLOW] {coin}  (no trades in 5m window — buf={buf_sz})"
                        # )

                # ── Composite notification (Phase 3) ──
                atr_for_gate = ind.get("atr", 0.0) if ind else 0.0
                self._notify_composite_alert(coin, comp, close_px,
                                             rsi=rsi_val, atr=atr_for_gate)

            except Exception as e:
                self.logger.warning(f"[BOOK] {coin} error: {e}")
        self.logger.info(sep)

    # ── Windows toast notifications ──────────────────────────────
    _rsi_alert_cooldown: Dict[str, float] = {}   # coin -> last alert timestamp
    RSI_ALERT_COOLDOWN_S = 1800                   # 30 min between alerts per coin

    def _notify_rsi_alert(self, coin: str, side: str, rsi: float, price: float, mfi: float = float('nan')):
        """Send a persistent Windows toast notification when RSI crosses a threshold.
        Includes MFI and order book snapshot. Suppresses duplicates within cooldown."""
        now = time.time()
        last = self._rsi_alert_cooldown.get(coin, 0.0)
        if now - last < self.RSI_ALERT_COOLDOWN_S:
            return
        self._rsi_alert_cooldown[coin] = now

        # Build MFI confirmation string
        if not np.isnan(mfi):
            if side == "long" and mfi <= 20:
                mfi_str = f"MFI={mfi:.1f} (confirmed)"
            elif side == "short" and mfi >= 80:
                mfi_str = f"MFI={mfi:.1f} (confirmed)"
            else:
                mfi_str = f"MFI={mfi:.1f}"
        else:
            mfi_str = "MFI=N/A"

        # Fetch order book snapshot at signal time (perp + spot)
        ob = self.analyze_order_book(coin)
        perp = ob.get("perp", {})
        spot = ob.get("spot", {})
        div = ob.get("divergence", "N/A")

        # Build compact book strings for notification
        def _short_book(label, bk):
            if not bk:
                return ""
            imb_pct = bk["imbalance"] * 100
            bias = "bid" if bk["imbalance"] > 0.55 else ("ask" if bk["imbalance"] < 0.45 else "bal")
            return f"{label}:{imb_pct:.0f}%{bias}"

        book_parts = [_short_book("P", perp), _short_book("S", spot)]
        book_str = " ".join(p for p in book_parts if p)
        if div and div != "N/A" and div != "neutral":
            # Extract short divergence tag
            div_tag = div.split("→")[0].strip() if "→" in div else div
            book_str += f" [{div_tag}]"

        if not _has_winotify:
            return

        direction = "\u2b06 LONG" if side == "long" else "\u2b07 SHORT"
        title = f"RSI Alert: {coin} {direction}"
        lines = [f"RSI={rsi:.1f} | {mfi_str} | ${price:,.2f}"]
        if book_str:
            lines.append(book_str)
        msg = "\n".join(lines)
        try:
            toast = _WinNotify(
                app_id="HyperliquidBot",
                title=title,
                msg=msg,
                duration="long",
            )
            toast.set_audio(audio.Default, loop=False)
            toast.show()
        except Exception as e:
            self.logger.debug(f"Toast notification failed: {e}")

    def generate_signal(self, df_15m: pd.DataFrame, coin: str = "") -> tuple[Literal["long", "short", None], float, dict]:
        """RSI reversal-entry signal.

        Logic:
        1. RSI crosses threshold (≤30 or ≥70) → enter *standby* (no trade yet).
        2. While in standby, track the deepest RSI reading (the "extreme").
        3. If RSI reverses back to the threshold (≥30 for long, ≤70 for short)
           → fire entry signal.
        4. If RSI returns fully to neutral (31+ for long-standby, 69- for short-standby)
           without first going deeper, cancel standby.
        """
        df = df_15m.copy()
        if len(df) < Config.RSI_PERIOD + 5:
            return None, 0.0, {}

        close = df["close"].astype(float)
        rsi_series = self.rsi(close, Config.RSI_PERIOD)
        atr_series = self.atr(df, period=Config.ATR_PERIOD)
        mfi_series = self.mfi(df, period=14)

        idx = self._latest_closed_index(df, Config.CANDLE_INTERVAL)
        if idx is None:
            return None, 0.0, {}
        if abs(idx) > len(df):
            return None, 0.0, {}

        rsi_val = float(rsi_series.iloc[idx])
        atr_val = float(atr_series.iloc[idx]) if not atr_series.empty else 0.0
        close_px = float(close.iloc[idx])
        mfi_val = float(mfi_series.iloc[idx]) if not mfi_series.empty else float('nan')

        if np.isnan(rsi_val) or np.isnan(atr_val) or atr_val <= 0:
            return None, 0.0, {}

        candle_ts = None
        try:
            ts_raw = df.iloc[idx].get("timestamp")
            if ts_raw is not None:
                candle_ts = int(ts_raw)
        except Exception:
            candle_ts = None

        indicators = {
            "candle_ts": candle_ts,
            "close": close_px,
            "rsi": rsi_val,
            "atr": atr_val,
            "mfi": mfi_val,
        }

        # ── RSI standby / reversal logic ──
        side = None
        sb = self._rsi_standby.get(coin) if coin else None

        long_thresh = float(Config.RSI_ENTRY_THRESHOLD)   # 30
        short_thresh = float(Config.RSI_SHORT_THRESHOLD)   # 70

        if sb is not None:
            # Already in standby — monitor for reversal
            if sb["side"] == "long":
                if rsi_val < sb["extreme"]:
                    # Still going deeper — update extreme, stay in standby
                    sb["extreme"] = rsi_val
                    self.logger.debug(f"[STANDBY] {coin} LONG deeper rsi={rsi_val:.2f}")
                elif rsi_val >= long_thresh:
                    # RSI reversed back UP to the threshold — fire LONG signal
                    side = "long"
                    self._rsi_standby[coin] = None
                    self.logger.info(
                        f"[STANDBY→ENTRY] {coin} LONG rsi={rsi_val:.2f} (reversed from extreme={sb['extreme']:.2f})"
                    )
                # If RSI is between extreme and threshold, still waiting
            else:  # short standby
                if rsi_val > sb["extreme"]:
                    sb["extreme"] = rsi_val
                    self.logger.debug(f"[STANDBY] {coin} SHORT deeper rsi={rsi_val:.2f}")
                elif rsi_val <= short_thresh:
                    side = "short"
                    self._rsi_standby[coin] = None
                    self.logger.info(
                        f"[STANDBY→ENTRY] {coin} SHORT rsi={rsi_val:.2f} (reversed from extreme={sb['extreme']:.2f})"
                    )
        else:
            # Not in standby — check if RSI just crossed a threshold
            if rsi_val <= long_thresh:
                # RSI entered oversold zone — go to standby, don't trade yet
                if coin:
                    self._rsi_standby[coin] = {"side": "long", "extreme": rsi_val}
                    self.logger.info(
                        f"[STANDBY] {coin} LONG standby activated rsi={rsi_val:.2f} — waiting for reversal"
                    )
            elif rsi_val >= short_thresh:
                if coin:
                    self._rsi_standby[coin] = {"side": "short", "extreme": rsi_val}
                    self.logger.info(
                        f"[STANDBY] {coin} SHORT standby activated rsi={rsi_val:.2f} — waiting for reversal"
                    )

        return side, rsi_val, indicators

    def analyze_and_maybe_trade(self, coin: str, df_15m: pd.DataFrame):
        """RSI-only: log indicators, decide, and enter if rules allow."""
        if df_15m is None or df_15m.empty:
            return

        signal, score, ind = self.generate_signal(df_15m, coin=coin)

        # Clean 1-line log (like RSI bot)
        if ind:
            rsi_val = ind.get("rsi", 0.0)
            atr_val = ind.get("atr", 0.0)
            close_px = ind.get("close", 0.0)
            mfi_val = ind.get("mfi", float('nan'))
            decision = signal.upper() if signal else "NONE"
            mfi_str = f"mfi={mfi_val:.1f}" if not np.isnan(mfi_val) else "mfi=N/A"
            self.logger.info(
                f"[ANALYZE] {coin} {Config.CANDLE_INTERVAL} close={close_px:.4f} "
                f"rsi={rsi_val:.2f} {mfi_str} atr={atr_val:.6g} | decision={decision}"
            )

            # Windows toast notification when RSI crosses threshold
            if signal:
                self._notify_rsi_alert(coin, signal, rsi_val, close_px, mfi_val)

        # SL cooldown: after a loss, require RSI to return to neutral (30-70) before re-entry.
        rsi_now = float(ind.get("rsi", 50.0)) if ind else 50.0
        with self._lock:
            if self._sl_rsi_neutral_required.get(coin, False):
                if Config.RSI_ENTRY_THRESHOLD < rsi_now < Config.RSI_SHORT_THRESHOLD:
                    # RSI is back in neutral zone — clear the cooldown
                    self._sl_rsi_neutral_required[coin] = False
                    self._sl_exit_cooldown_until.pop(coin, None)
                    self.logger.info(f"[COOLDOWN CLEARED] {coin} RSI returned to neutral ({rsi_now:.1f})")
                else:
                    return  # still waiting for neutral RSI

        # Time-based cooldown floor (if configured)
        cooldown_s = float(getattr(Config, "SL_COOLDOWN_MINUTES", 0.0) or 0.0) * 60.0
        if cooldown_s > 0:
            with self._lock:
                cd_until = float(self._sl_exit_cooldown_until.get(coin, 0.0))
            if cd_until and time.time() < cd_until:
                return

        # Do not open another position for the same coin
        with self._lock:
            if coin in self.positions:
                return

        if not signal:
            return

        # Entry uses current market price
        entry_price = self.api.get_current_price(coin)
        if entry_price is None:
            return
        is_buy = signal == "long"

        # Per-coin leverage for paper mode
        coin_lev = Config.COIN_LEVERAGE_MAP.get(coin.upper())

        if Config.USE_ATR_TPSL:
            atr_val = float(ind.get("atr", 0.0)) if ind else 0.0
            if atr_val <= 0:
                return
            sl_dist = atr_val * Config.ATR_SL_MULT
            tp_dist = atr_val * Config.ATR_TP_MULT
            tp_price = entry_price + tp_dist if is_buy else entry_price - tp_dist
            sl_price = entry_price - sl_dist if is_buy else entry_price + sl_dist
        else:
            tp_price = entry_price * (1 + Config.TP_PERCENT / 100) if is_buy else entry_price * (1 - Config.TP_PERCENT / 100)
            sl_price = entry_price * (1 - Config.SL_PERCENT / 100) if is_buy else entry_price * (1 + Config.SL_PERCENT / 100)

        if Config.PAPER_TRADING:
            self._paper_try_open(coin, signal, float(entry_price), float(tp_price), float(sl_price), source="scan")
        else:
            self._live_try_open(coin, signal, float(entry_price), float(tp_price), float(sl_price), source="scan")

    def get_account_equity(self) -> float:
        if Config.PAPER_TRADING:
            # Net liquidation (includes unrealized PnL).
            try:
                snapshot = self.build_status_snapshot()
                return float(snapshot.get("equity", 0.0))
            except Exception:
                return float(self._paper_balance())

        # Prefer the official SDK path when available (more consistent with live preflight).
        if self._live is not None:
            try:
                equity = float(self._live.fetch_equity())
                if equity >= 0:
                    self._last_live_equity = equity
                return equity
            except Exception as e:
                self.logger.warning(f"Equity fetch failed (sdk): {e}")

        # Fallback: raw /info call (robust to empty/non-JSON responses).
        try:
            payload = {"type": "clearinghouseState", "user": Config.ADDRESS}
            r = requests.post(Config.INFO_URL, json=payload, timeout=10)
            text = (r.text or "").strip()
            if not text:
                raise ValueError(f"empty response (status={getattr(r, 'status_code', 'NA')})")
            resp = r.json()
            ms = (resp or {}).get("marginSummary") or {}
            if "accountValue" in ms:
                equity = float(ms.get("accountValue") or 0.0)
                self._last_live_equity = equity
                return equity
            raise ValueError(f"missing marginSummary.accountValue (keys={list((resp or {}).keys())})")
        except Exception as e:
            # Keep log concise but actionable.
            self.logger.warning(f"Equity fetch failed: {e}")

        if self._last_live_equity is not None:
            return float(self._last_live_equity)
        # Last-resort: don't lie with 1000.0; return 0.0 so monitoring shows a problem.
        return 0.0

    def calculate_size(self, coin: str, entry_price: float) -> str:
        """Legacy helper (kept for compatibility).

        Paper mode now sizes by reserved margin + leverage (see `_paper_try_open`).
        Live mode sizing remains undefined.
        """
        if Config.PAPER_TRADING:
            leverage = self._paper_effective_leverage(coin)
            margin = min(float(self.cash or 0.0), self._paper_target_margin())
            if margin <= 0 or entry_price <= 0:
                return "0.0"
            size = (margin * leverage) / entry_price
            return f"{float(size):.6f}"

        equity = self.get_account_equity()
        risk_amount = equity * (Config.RISK_PERCENT / 100)
        sl_distance = entry_price * (Config.SL_PERCENT / 100)
        if sl_distance == 0:
            return "0.001"
        size = risk_amount / sl_distance
        return f"{size:.6f}"

    def check_exits_market_price(self):
        """Market-price TP/SL checks for open positions.

        - Paper mode: closes simulated positions on TP/SL.
        - Live mode: reconciles on-exchange position state and optionally enforces bot-side TP/SL
          only when `fallback_watch` was enabled for that position.
        """
        with self._lock:
            coins = list(self.positions.keys())

        for coin in coins:
            with self._lock:
                pos = self.positions.get(coin)
            if not pos:
                continue

            # Live: if TP/SL orders are missing for an open position, switch to bot-side watch mode.
            if (not Config.PAPER_TRADING) and self._live is not None:
                now = time.time()
                last = float(self._last_live_tpsl_check_ts.get(coin, 0.0))
                # Check at most once every 15s per coin.
                if (now - last) >= 15.0:
                    self._last_live_tpsl_check_ts[coin] = now
                    try:
                        seen = int(self._live.get_frontend_tpsl_count(coin))
                    except Exception as e:
                        self.logger.warning(f"[LIVE TPSL CHECK] failed for {coin} (safe skip): {e}")
                        seen = 2

                    # If the position is already closed on-exchange, TP/SL orders being missing is expected.
                    # Avoid switching to WATCH based on stale local state.
                    if seen < 2:
                        try:
                            szi_now = float(self._live.get_position_size(coin))
                            if abs(float(szi_now)) <= 0.0:
                                continue
                        except Exception as e:
                            self.logger.warning(
                                f"[LIVE TPSL CHECK] position_size failed for {coin} (safe skip): {e}"
                            )
                            continue

                    if seen < 2 and (not bool(pos.get("fallback_watch", False))):
                        # Try a repair pass (cancel+replace brackets) before falling back to WATCH.
                        repaired_ok = False
                        if bool(getattr(Config, "LIVE_TPSL_REPAIR_ON_MISSING", True)) and hasattr(
                            self._live, "repair_tpsl_for_position"
                        ):
                            try:
                                cooldown = float(getattr(Config, "LIVE_TPSL_REPAIR_COOLDOWN_SECONDS", 60.0))
                            except Exception:
                                cooldown = 60.0
                            last_rep = float(self._last_live_tpsl_repair_ts.get(coin, 0.0))
                            if (now - last_rep) >= float(cooldown):
                                self._last_live_tpsl_repair_ts[coin] = now
                                try:
                                    rep_ok, rep_seen, rep_errs = self._live.repair_tpsl_for_position(
                                        coin=str(coin),
                                        tp_price=float(pos.get("tp_price") or 0.0),
                                        sl_price=float(pos.get("sl_price") or 0.0),
                                        logger=self.logger,
                                    )
                                    repaired_ok = bool(rep_ok) and (int(rep_seen) >= 2)
                                    if repaired_ok:
                                        seen = int(rep_seen)
                                        self.logger.warning(
                                            f"[TPSL REPAIR OK] {coin}: restored TP/SL visibility (seen={int(rep_seen)})"
                                        )
                                        self._record_trade_event(
                                            {
                                                "type": "LIVE_TPSL_REPAIR_OK",
                                                "source": "monitor",
                                                "coin": coin,
                                                "trade_id": str(pos.get("trade_id", "")),
                                                "tpsl_orders_seen": int(rep_seen),
                                                "errors": list(rep_errs or []),
                                            }
                                        )
                                    else:
                                        self.logger.warning(
                                            f"[TPSL REPAIR FAIL] {coin}: repair did not restore visibility (seen={int(rep_seen)}) errors={rep_errs}"
                                        )
                                        self._record_trade_event(
                                            {
                                                "type": "LIVE_TPSL_REPAIR_FAIL",
                                                "source": "monitor",
                                                "coin": coin,
                                                "trade_id": str(pos.get("trade_id", "")),
                                                "tpsl_orders_seen": int(rep_seen),
                                                "errors": list(rep_errs or []),
                                            }
                                        )
                                except Exception as e:
                                    self.logger.warning(f"[TPSL REPAIR FAIL] {coin}: exception (safe skip): {e}")
                                    self._record_trade_event(
                                        {
                                            "type": "LIVE_TPSL_REPAIR_FAIL",
                                            "source": "monitor",
                                            "coin": coin,
                                            "trade_id": str(pos.get("trade_id", "")),
                                            "tpsl_orders_seen": int(seen),
                                            "errors": [f"exception: {e}"],
                                        }
                                    )

                        if repaired_ok:
                            with self._lock:
                                if coin in self.positions:
                                    trade_id = str(self.positions[coin].get("trade_id", ""))
                                    if trade_id and trade_id in self.trades:
                                        self.trades[trade_id]["tpsl_orders_seen"] = int(seen)
                            # Do not switch to WATCH if we repaired brackets.
                        else:
                            with self._lock:
                                if coin in self.positions:
                                    self.positions[coin]["fallback_watch"] = True
                                    trade_id = str(self.positions[coin].get("trade_id", ""))
                                    if trade_id and trade_id in self.trades:
                                        self.trades[trade_id]["fallback_watch"] = True
                                        self.trades[trade_id]["tpsl_orders_seen"] = int(seen)
                            self.logger.warning(
                                f"[LIVE TPSL MISSING] {coin}: TP/SL orders not found (seen={seen}); switching to WATCH mode"
                            )
                            self._record_trade_event(
                                {
                                    "type": "LIVE_TPSL_MISSING",
                                    "source": "monitor",
                                    "coin": coin,
                                    "trade_id": str(pos.get("trade_id", "")),
                                    "tpsl_orders_seen": int(seen),
                                    "action": "watch",
                                }
                            )

            px = self.api.get_current_price(coin)
            if px is None:
                continue

            side = pos["side"]
            entry = float(pos["entry_price"])
            tp = float(pos["tp_price"])
            sl = float(pos["sl_price"])
            size = float(pos["size"])

            # Live: if the on-exchange position is gone, mark closed and forget locally.
            if (not Config.PAPER_TRADING) and self._live is not None:
                try:
                    szi = float(self._live.get_position_size(coin))
                except Exception as e:
                    self.logger.warning(f"[LIVE RECON] user_state failed for {coin} (safe skip): {e}")
                    szi = 0.0

                # Dust sweep: if there's a tiny leftover position, try to close it.
                if abs(float(szi)) > 0.0 and px is not None:
                    try:
                        dust_usd = float(getattr(Config, "LIVE_DUST_MAX_NOTIONAL_USD", 2.0) or 0.0)
                    except Exception:
                        dust_usd = 2.0
                    if dust_usd > 0.0:
                        notional = abs(float(szi)) * float(px)
                        if notional <= float(dust_usd):
                            now2 = time.time()
                            last2 = float(self._last_live_dust_close_ts.get(coin, 0.0) or 0.0)
                            if (now2 - last2) >= 30.0:
                                self._last_live_dust_close_ts[coin] = now2
                                try:
                                    _ = self._live.market_close_dust(coin, logger=self.logger)
                                    self.logger.warning(
                                        f"[LIVE DUST SWEEP] {coin} szi={float(szi):.8f} notional~${notional:.4f}: sent reduce-only market close"
                                    )
                                except Exception as e:
                                    self.logger.warning(f"[LIVE DUST SWEEP] failed for {coin} (safe skip): {e}")

                if abs(szi) <= 0.0:
                    with self._lock:
                        if coin not in self.positions:
                            continue
                        trade_id = str(self.positions.get(coin, {}).get("trade_id", ""))
                        if trade_id and trade_id in self.trades:
                            self.trades[trade_id].update(
                                {
                                    "closed_at": self._now_iso(),
                                    "status": "CLOSED",
                                    "reason": "POSITION_CLOSED",
                                    "exit_price": float(px),
                                    "pnl": None,
                                }
                            )
                        self.positions.pop(coin, None)

                        # Count this as an exit even if PnL is unknown.
                        self._exits += 1

                    # Best-effort: fetch exchange-reported realized PnL (closedPnl) for this coin
                    # since the trade opened. This covers bracket TP/SL exits where we don't
                    # have a market_close response/oid.
                    try:
                        if trade_id and (self._live is not None):
                            t = self.trades.get(trade_id) if trade_id else None
                            start_ms = None
                            if isinstance(t, dict):
                                start_ms = t.get("opened_ms")
                                if not isinstance(start_ms, int):
                                    start_ms = self._iso_to_ms(str(t.get("opened_at") or ""))
                            now_ms = int(time.time() * 1000)
                            if start_ms is None:
                                start_ms = now_ms - 30 * 60_000
                            pnl_ex, oids = self._live.fetch_closed_pnl_for_coin(
                                coin=coin,
                                start_time_ms=int(start_ms) - 5_000,
                                end_time_ms=int(now_ms) + 5_000,
                            )
                            if pnl_ex is not None and trade_id and trade_id in self.trades:
                                with self._lock:
                                    self.trades[trade_id]["pnl"] = float(pnl_ex)
                                    self.trades[trade_id]["pnl_source"] = "exchange_closedPnl_coin"
                                    self.trades[trade_id]["fill_oids"] = list({int(x) for x in (oids or [])})
                                    self._realized_pnl += float(pnl_ex)
                                    if float(pnl_ex) >= 0:
                                        self._wins += 1
                                    else:
                                        self._losses += 1
                                    # Infer TP vs SL from PnL sign
                                    inferred_reason = "TP" if float(pnl_ex) >= 0 else "SL"
                                    self.trades[trade_id]["reason"] = inferred_reason
                                    # Apply SL cooldown on loss
                                    if float(pnl_ex) < 0:
                                        if getattr(Config, "SL_COOLDOWN_RSI_NEUTRAL", False):
                                            self._sl_rsi_neutral_required[coin] = True
                                        _cd_s = float(getattr(Config, "SL_COOLDOWN_MINUTES", 0) or 0) * 60
                                        if _cd_s > 0:
                                            self._sl_exit_cooldown_until[coin] = time.time() + _cd_s
                                # Persist the closed trade once PnL is known.
                                try:
                                    self._maybe_write_closed_trade_to_history(str(trade_id))
                                except Exception:
                                    pass
                    except Exception as e:
                        self.logger.warning(f"[LIVE PNL] reconcile closedPnl lookup failed for {coin} (safe skip): {e}")
                    self._record_trade_event(
                        {
                            "type": "EXIT",
                            "source": "reconcile",
                            "coin": coin,
                            "side": side,
                            "trade_id": trade_id,
                            "entry_price": float(entry),
                            "exit_price": float(px),
                            "size": float(size),
                            "pnl": None,
                            "reason": "POSITION_CLOSED",
                            "equity_after": float(self.get_account_equity()),
                        }
                    )
                    self.export_status_snapshot()
                    continue

            hit_tp = (side == "long" and px >= tp) or (side == "short" and px <= tp)
            hit_sl = (side == "long" and px <= sl) or (side == "short" and px >= sl)
            if not (hit_tp or hit_sl):
                continue

            # Live: only enforce bot-side exit when fallback_watch is enabled.
            if (not Config.PAPER_TRADING) and (not bool(pos.get("fallback_watch", False))):
                continue

            reason = "TP" if hit_tp else "SL"
            exit_price = float(px)
            pnl = (exit_price - entry) * size if side == "long" else (entry - exit_price) * size

            margin = float(pos.get("margin", 0.0) or 0.0)
            leverage = int(pos.get("leverage", 1) or 1)

            with self._lock:
                # Ensure not already closed by another thread
                if coin not in self.positions:
                    continue
                trade_id = str(self.positions.get(coin, {}).get("trade_id", ""))
                if Config.PAPER_TRADING:
                    # Release reserved margin + apply PnL to cash.
                    self.cash = float(self.cash or 0.0) + float(margin) + float(pnl)
                    self.margin_in_use = float(self.margin_in_use or 0.0) - float(margin)
                    if self.margin_in_use < 0 and abs(self.margin_in_use) < 1e-9:
                        self.margin_in_use = 0.0
                    self._realized_pnl += float(pnl)
                    self._exits += 1
                    if pnl >= 0:
                        self._wins += 1
                    else:
                        self._losses += 1
                    # Apply SL cooldown on loss (paper)
                    if pnl < 0:
                        if getattr(Config, "SL_COOLDOWN_RSI_NEUTRAL", False):
                            self._sl_rsi_neutral_required[coin] = True
                        _cd_s = float(getattr(Config, "SL_COOLDOWN_MINUTES", 0) or 0) * 60
                        if _cd_s > 0:
                            self._sl_exit_cooldown_until[coin] = time.time() + _cd_s

                    if trade_id and trade_id in self.trades:
                        self.trades[trade_id].update(
                            {
                                "exit_price": float(exit_price),
                                "closed_at": self._now_iso(),
                                "pnl": float(pnl),
                                "reason": reason,
                                "status": "CLOSED",
                                "leverage": int(leverage),
                                "margin": float(margin),
                            }
                        )

                    # Paper mode removes the position immediately.
                    self.positions.pop(coin, None)

            # Live: close on exchange first; only remove local state if close submission succeeded.
            if (not Config.PAPER_TRADING) and self._live is not None:
                close_resp = None
                try:
                    close_resp = self._live.market_close(coin, sz=None, logger=self.logger)
                except Exception as e:
                    self.logger.warning(f"[LIVE EXIT] market_close failed for {coin}: {e}")
                    # Keep local position so we can retry on the next poll.
                    continue

                # Best-effort: use userFillsByTime + exit oid to get accurate realized PnL.
                pnl_ex: float | None = None
                exit_fill = None
                try:
                    exit_fill = self._live.parse_order_fill(close_resp)
                    now_ms = int(time.time() * 1000)
                    if isinstance(exit_fill, dict) and isinstance(exit_fill.get("oid"), int):
                        pnl_ex = self._live.fetch_closed_pnl_for_oid(
                            oid=int(exit_fill["oid"]),
                            start_time_ms=now_ms - 120_000,
                            end_time_ms=now_ms + 120_000,
                        )
                except Exception as e:
                    self.logger.warning(f"[LIVE PNL] closedPnl lookup failed for {coin} (safe skip): {e}")

                with self._lock:
                    if coin in self.positions:
                        # Update live counters + ledger based on our observed trigger price.
                        pnl_to_use = float(pnl_ex) if isinstance(pnl_ex, (int, float)) else float(pnl)
                        self._realized_pnl += float(pnl_to_use)
                        self._exits += 1
                        if float(pnl_to_use) >= 0:
                            self._wins += 1
                        else:
                            self._losses += 1
                        # Apply SL cooldown on loss (live bot-side exit)
                        if float(pnl_to_use) < 0:
                            if getattr(Config, "SL_COOLDOWN_RSI_NEUTRAL", False):
                                self._sl_rsi_neutral_required[coin] = True
                            _cd_s = float(getattr(Config, "SL_COOLDOWN_MINUTES", 0) or 0) * 60
                            if _cd_s > 0:
                                self._sl_exit_cooldown_until[coin] = time.time() + _cd_s
                        if trade_id and trade_id in self.trades:
                            self.trades[trade_id].update(
                                {
                                    "exit_price": float(exit_price),
                                    "closed_at": self._now_iso(),
                                    "pnl": float(pnl_to_use),
                                    "reason": reason,
                                    "status": "CLOSED",
                                    "leverage": int(leverage),
                                    "margin": float(margin),
                                    "exit_oid": self._to_int(exit_fill.get("oid") if isinstance(exit_fill, dict) else None),
                                    "exit_fill_px": self._to_float(exit_fill.get("avgPx") if isinstance(exit_fill, dict) else None),
                                    "pnl_source": "exchange_closedPnl_oid" if isinstance(pnl_ex, (int, float)) else "bot_px",
                                }
                            )
                        self.positions.pop(coin, None)

                        # Persist closed trade to trade_history.json.
                        try:
                            if trade_id:
                                self._maybe_write_closed_trade_to_history(str(trade_id))
                        except Exception:
                            pass

            self.logger.info(
                f"[{'PAPER' if Config.PAPER_TRADING else 'REAL'} EXIT] {coin} {side.upper()} @ {exit_price:.4f} | "
                f"PnL: {pnl:+.2f} | Reason: {reason} | lev={leverage} margin={margin:.2f} | "
                f"cash={float(self.cash or 0.0):.2f} balance={self._paper_balance():.2f}"
            )

            self._record_trade_event(
                {
                    "type": "EXIT",
                    "source": "price_poller",
                    "coin": coin,
                    "side": side,
                    "trade_id": trade_id,
                    "entry_price": float(entry),
                    "exit_price": float(exit_price),
                    "size": float(size),
                    "pnl": float(pnl),
                    "reason": reason,
                    "leverage": int(leverage),
                    "margin": float(margin),
                    "cash_after": float(self.cash or 0.0) if Config.PAPER_TRADING else None,
                    "equity_after": float(self.get_account_equity()),
                }
            )
            self.export_status_snapshot()

    def close_all_positions(self, reason: str = "MANUAL") -> None:
        """Force-close all open paper positions at current market price.

        Use this when you want to reset state between strategy versions.
        """
        if not Config.PAPER_TRADING:
            self.logger.warning("[CLOSE ALL] Not supported in live mode")
            return

        with self._lock:
            coins = list(self.positions.keys())

        if not coins:
            self.logger.info("[CLOSE ALL] No open positions")
            return

        for coin in coins:
            with self._lock:
                pos = self.positions.get(coin)
            if not pos:
                continue

            px = self.api.get_current_price(coin)
            if px is None:
                self.logger.warning(f"[CLOSE ALL] Skipping {coin}: no price")
                continue

            side = str(pos.get("side"))
            entry = float(pos.get("entry_price", 0.0) or 0.0)
            size = float(pos.get("size", 0.0) or 0.0)
            exit_price = float(px)
            pnl = (exit_price - entry) * size if side == "long" else (entry - exit_price) * size

            margin = float(pos.get("margin", 0.0) or 0.0)
            leverage = int(pos.get("leverage", 1) or 1)

            with self._lock:
                if coin not in self.positions:
                    continue
                trade_id = str(self.positions.get(coin, {}).get("trade_id", ""))

                self.cash = float(self.cash or 0.0) + float(margin) + float(pnl)
                self.margin_in_use = float(self.margin_in_use or 0.0) - float(margin)
                if self.margin_in_use < 0 and abs(self.margin_in_use) < 1e-9:
                    self.margin_in_use = 0.0
                self._realized_pnl += float(pnl)
                self._exits += 1
                if pnl >= 0:
                    self._wins += 1
                else:
                    self._losses += 1

                if trade_id and trade_id in self.trades:
                    self.trades[trade_id].update(
                        {
                            "exit_price": float(exit_price),
                            "closed_at": self._now_iso(),
                            "pnl": float(pnl),
                            "reason": str(reason),
                            "status": "CLOSED",
                            "leverage": int(leverage),
                            "margin": float(margin),
                        }
                    )

                self.positions.pop(coin, None)

            self.logger.info(
                f"[PAPER EXIT] {coin} {side.upper()} @ {exit_price:.4f} | "
                f"PnL: {pnl:+.2f} | Reason: {reason} | lev={leverage} margin={margin:.2f} | "
                f"cash={float(self.cash or 0.0):.2f} balance={self._paper_balance():.2f}"
            )

            self._record_trade_event(
                {
                    "type": "EXIT",
                    "source": "manual_close_all",
                    "coin": coin,
                    "side": side,
                    "trade_id": trade_id,
                    "entry_price": float(entry),
                    "exit_price": float(exit_price),
                    "size": float(size),
                    "pnl": float(pnl),
                    "reason": str(reason),
                    "leverage": int(leverage),
                    "margin": float(margin),
                    "cash_after": float(self.cash or 0.0),
                    "equity_after": float(self.get_account_equity()),
                }
            )

        self.export_status_snapshot()

    def log_open_positions(self):
        """Logs current open positions with unrealized PnL (paper mode) and TP/SL."""
        with self._lock:
            items = list(self.positions.items())
            cash = float(self.cash or 0.0) if Config.PAPER_TRADING else 0.0
            margin_in_use = float(self.margin_in_use or 0.0) if Config.PAPER_TRADING else 0.0
            balance = (cash + margin_in_use) if Config.PAPER_TRADING else float(self.get_account_equity())

        if not items:
            self.logger.info("[POSITIONS] none")
            return

        if Config.PAPER_TRADING:
            self.logger.info(
                f"[FUNDS] cash={cash:.2f} margin_in_use={margin_in_use:.2f} balance={balance:.2f} | "
                f"per_trade_margin={Config.PAPER_MARGIN_PER_TRADE_PCT:.2f}% min_margin={Config.PAPER_MIN_MARGIN:.2f}"
            )

        self.logger.info(f"[POSITIONS] open={len(items)} balance={balance:.2f}")

        for coin, pos in items:
            try:
                px = self.api.get_current_price(coin)
                if px is None:
                    px = float(pos.get("entry_price", 0.0))

                side = str(pos.get("side"))
                entry = float(pos.get("entry_price", 0.0))
                size = float(pos.get("size", 0.0))
                tp = float(pos.get("tp_price", 0.0))
                sl = float(pos.get("sl_price", 0.0))

                leverage = int(pos.get("leverage", 1) or 1)
                margin = float(pos.get("margin", 0.0) or 0.0)
                notional = float(pos.get("notional", entry * size) or 0.0)

                upnl = (px - entry) * size if side == "long" else (entry - px) * size
                upnl_pct = (upnl / balance * 100.0) if balance > 0 else 0.0

                self.logger.info(
                    f"[POSITION] {coin} {side.upper()} entry={entry:.4f} px={px:.4f} size={size:.6f} "
                    f"uPnL={upnl:+.2f} ({upnl_pct:+.2f}%) lev={leverage} margin={margin:.2f} notional={notional:.2f} "
                    f"TP={tp:.4f} SL={sl:.4f}"
                )
            except Exception as e:
                self.logger.warning(f"[POSITIONS] failed to log {coin}: {e}")

    def on_new_candle(self, coin: str):
        df = self.api.get_candles_15m(coin)
        if len(df) == 0:
            return
        latest = df.iloc[-1]
        self.logger.debug(f"New candle {coin} | Close: {latest['close']:.2f} | Vol: {latest['volume']:.0f}")

        # Opportunistically check exits on candle updates as well.
        if Config.PAPER_TRADING:
            self.check_exits_market_price()

        # === Check existing positions for exit (paper simulation or real tracking) ===
        with self._lock:
            if coin in self.positions:
                return  # No new entry if position open
            # Avoid duplicate WS-driven entry attempts while one is inflight.
            if (not Config.PAPER_TRADING) and (coin in self._live_entry_inflight):
                return

        # === New signal check (RSI reversal) ===
        signal, score, ind = self.generate_signal(df, coin=coin)
        if not signal:
            return

        # SL cooldown: after a loss, require RSI to return to neutral before re-entry.
        rsi_now = float(ind.get("rsi", 50.0)) if isinstance(ind, dict) else 50.0
        with self._lock:
            if self._sl_rsi_neutral_required.get(coin, False):
                if Config.RSI_ENTRY_THRESHOLD < rsi_now < Config.RSI_SHORT_THRESHOLD:
                    self._sl_rsi_neutral_required[coin] = False
                    self._sl_exit_cooldown_until.pop(coin, None)
                    self.logger.info(f"[COOLDOWN CLEARED] {coin} RSI returned to neutral ({rsi_now:.1f})")
                else:
                    return

        cooldown_s = float(getattr(Config, "SL_COOLDOWN_MINUTES", 0.0) or 0.0) * 60.0
        if cooldown_s > 0:
            with self._lock:
                cd_until = float(self._sl_exit_cooldown_until.get(coin, 0.0))
            if cd_until and time.time() < cd_until:
                return

        # WS can fire many times per candle (updates to the in-progress candle).
        # De-dup signals by the CLOSED candle timestamp used for the decision.
        candle_ts = None
        if isinstance(ind, dict):
            candle_ts = ind.get("candle_ts")
        key = f"{signal}:{candle_ts}" if candle_ts is not None else f"{signal}:na"
        last_key = str(self._last_ws_signal_key.get(coin) or "")

        # If we're in a live cooldown window, do not spam [SIGNAL] logs.
        if not Config.PAPER_TRADING:
            cd_until = float(self._live_entry_cooldown_until.get(coin, 0.0) or 0.0)
            if cd_until and time.time() < cd_until:
                if key != last_key:
                    self._last_ws_signal_key[coin] = key
                return

        # Throttle WS-driven entry attempts; periodic_scan will also attempt entries.
        now_ts = time.time()
        last_attempt = float(self._last_ws_entry_attempt_ts.get(coin, 0.0) or 0.0)
        if (now_ts - last_attempt) < 5.0 and key == last_key:
            return

        entry_price = float(self.api.get_current_price(coin) or latest['close'])

        is_buy = signal == "long"
        if Config.USE_ATR_TPSL:
            # Use the closed-candle ATR already computed by generate_signal
            # (consistent with the RSI decision candle).
            atr_val = float(ind.get("atr", 0.0)) if isinstance(ind, dict) else 0.0
            if atr_val <= 0:
                return
            sl_dist = atr_val * Config.ATR_SL_MULT
            tp_dist = atr_val * Config.ATR_TP_MULT
            tp_price = entry_price + tp_dist if is_buy else entry_price - tp_dist
            sl_price = entry_price - sl_dist if is_buy else entry_price + sl_dist
        else:
            tp_price = entry_price * (1 + Config.TP_PERCENT / 100) if is_buy else entry_price * (1 - Config.TP_PERCENT / 100)
            sl_price = entry_price * (1 - Config.SL_PERCENT / 100) if is_buy else entry_price * (1 + Config.SL_PERCENT / 100)

        # Log the signal only once per (signal, closed_candle_ts) per coin.
        if key != last_key:
            self._last_ws_signal_key[coin] = key
            rsi_val = float(ind.get("rsi") or 0.0) if isinstance(ind, dict) else float(score)
            atr_val_log = float(ind.get("atr") or 0.0) if isinstance(ind, dict) else 0.0
            mfi_val_log = float(ind.get("mfi") or float('nan')) if isinstance(ind, dict) else float('nan')
            mfi_str = f"mfi={mfi_val_log:.1f}" if not np.isnan(mfi_val_log) else "mfi=N/A"
            self.logger.info(
                f"[SIGNAL] {coin} {signal.upper()} @ {entry_price:.4f} | "
                f"rsi={rsi_val:.2f} {mfi_str} atr={atr_val_log:.6g}"
            )
            # Windows toast notification for RSI signal
            self._notify_rsi_alert(coin, signal, rsi_val, entry_price, mfi_val_log)

        # Trade execution enabled
        if Config.PAPER_TRADING:
            self._paper_try_open(coin, signal, float(entry_price), float(tp_price), float(sl_price), source="ws")
        else:
            self._last_ws_entry_attempt_ts[coin] = time.time()
            self._live_try_open(coin, signal, float(entry_price), float(tp_price), float(sl_price), source="ws")