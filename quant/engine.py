"""Quant engine — live signal pipeline that ties factors → regime → scorer → risk → trade decision.

This is the live equivalent of backtest.py.  It evaluates current market state
for each coin and produces actionable trade signals with full risk parameters.

Usage:
    engine = QuantEngine(api, logger)
    signals = engine.evaluate_all()       # returns list[TradeSignal]
    for sig in signals:
        # sig.coin, sig.side, sig.tp_price, sig.sl_price, sig.size, ...
        executor.enter_with_atr_tpsl(...)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Literal, TYPE_CHECKING

import pandas as pd

from quant.factors import compute_all, atr as compute_atr
from quant.regime import Regime, detect_regime
from quant.scorer import score_bar
from quant.risk import compute_tpsl, compute_position_size, correlation_check, drawdown_check

if TYPE_CHECKING:
    import logging
    from hyperliquid_api import HyperliquidAPI


# ────────────────────────────────────────────────────────────
# Optimal parameters (from sweep)
# ────────────────────────────────────────────────────────────

@dataclass
class QuantConfig:
    coins: list[str] = field(default_factory=lambda: ["BTC", "ETH", "HYPE", "TON", "ASTER", "NEAR", "LINK", "TAO", "ENA", "XPL"])
    entry_threshold: float = 50.0
    tp_atr_mult: float = 4.0
    sl_atr_mult: float = 1.75    # validated by 1H walk-forward (modal 70% windows)
    risk_pct: float = 0.5
    cooldown_bars: int = 3       # 1H bars → 3h cooldown (modal in WF)
    leverage_map: dict = field(default_factory=lambda: {"BTC": 40, "ETH": 25, "HYPE": 10, "TON": 10, "ASTER": 5, "NEAR": 10, "LINK": 10, "TAO": 5, "ENA": 10, "XPL": 10})
    max_positions: int = 10
    max_margin_pct: float = 30.0
    max_drawdown_pct: float = 15.0
    correlation_gate: bool = True
    candle_interval: str = "1h"  # decisions on 1H closes (validated by walk-forward)
    candle_limit: int = 300         # bars to fetch (need ~62 for warm-up; 300 = ~12.5d of 1h)
    # Global consecutive-loss cooldown
    consec_loss_threshold: int = 3        # after N losses in a row across ALL coins
    consec_loss_cooldown_min: int = 120   # pause new entries for this many minutes
    # Min margin to enter a trade (avoid dust on illiquid alts)
    min_margin_usd: float = 10.0
    # Per-coin parameter overrides (e.g. validated via per-symbol walk-forward).
    # Keys are coin names exactly as listed in `coins` (e.g. "xyz:CL").
    # Each value may set: th, tp, sl, cd, risk, lev (any subset).
    per_coin_overrides: dict = field(default_factory=dict)


# ────────────────────────────────────────────────────────────
# Trade signal output
# ────────────────────────────────────────────────────────────

@dataclass
class TradeSignal:
    coin: str
    side: Literal["long", "short"]
    score: float            # composite score
    regime: str             # regime name
    entry_price: float
    tp_price: float
    sl_price: float
    size: float             # coin units
    margin: float           # USD
    leverage: int
    atr: float
    components: dict        # factor breakdown


# ────────────────────────────────────────────────────────────
# Engine
# ────────────────────────────────────────────────────────────

def _resample_to_1h(df_in: pd.DataFrame) -> pd.DataFrame:
    """Resample OHLCV to 1h for regime detection.

    No-op when input is already 1h (or coarser). Detected via median bar spacing.
    """
    if len(df_in) >= 3:
        ts = df_in["timestamp"].astype("int64").to_numpy()
        median_step_ms = int(pd.Series(ts[1:] - ts[:-1]).median())
        if median_step_ms >= 60 * 60 * 1000:  # already ≥1h
            return df_in.reset_index(drop=True)
    df = df_in.copy()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="ms")
    df = df.set_index("dt")
    ohlcv = df.resample("1h").agg({
        "timestamp": "first",
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna(subset=["timestamp"])
    ohlcv["timestamp"] = ohlcv["timestamp"].astype(int)
    return ohlcv.reset_index(drop=True)


class QuantEngine:
    """Live quant signal engine.

    Call evaluate_all() on each scan cycle to get trade signals.
    The engine handles candle fetching, factor computation, regime detection,
    scoring, cooldown, correlation, and risk sizing.
    """

    def __init__(
        self,
        api: HyperliquidAPI,
        logger: logging.Logger,
        cfg: QuantConfig | None = None,
    ):
        self.api = api
        self.logger = logger
        self.cfg = cfg or QuantConfig()

        # Cooldown tracking: coin → timestamp_ms of last exit
        self._last_exit_ts: dict[str, int] = {}
        # Equity tracking for drawdown circuit breaker
        self._peak_equity: float = 0.0
        self._starting_equity: float = 0.0
        # Global consecutive-loss tracking
        self._consec_losses: int = 0
        self._global_pause_until_ms: int = 0
        self._last_recorded_equity: float | None = None
        # Cumulative win-rate (since live launch on 2026-04-19 UTC); HL fills = source of truth
        self._wr_start_ms: int = int(datetime(2026, 4, 19, tzinfo=timezone.utc).timestamp() * 1000)
        self._wr_cache: tuple[int, int, float] | None = None  # (wins, losses, pnl_sum)
        self._wr_cache_ts: int = 0
        self._wr_cache_ttl_ms: int = 5 * 60 * 1000  # 5 min

    def set_starting_equity(self, equity: float) -> None:
        self._starting_equity = equity
        self._peak_equity = max(self._peak_equity, equity)

    def record_exit(self, coin: str, pnl: float | None = None) -> None:
        """Call when a position is closed to start cooldown timer.

        If pnl is provided, also tracks consecutive losses for global cooldown.
        """
        self._last_exit_ts[coin] = int(time.time() * 1000)
        if pnl is not None:
            if pnl <= 0:
                self._consec_losses += 1
                if self._consec_losses >= self.cfg.consec_loss_threshold:
                    pause_ms = self.cfg.consec_loss_cooldown_min * 60 * 1000
                    self._global_pause_until_ms = int(time.time() * 1000) + pause_ms
                    self.logger.warning(
                        f"[QUANT] Global cooldown engaged: {self._consec_losses} consecutive losses. "
                        f"No new entries for {self.cfg.consec_loss_cooldown_min} min."
                    )
            else:
                self._consec_losses = 0

    def _params_for(self, coin: str) -> dict:
        """Resolve effective per-coin strategy params, applying any per_coin_overrides."""
        cfg = self.cfg
        ov = (cfg.per_coin_overrides or {}).get(coin, {}) or {}
        return {
            "th": float(ov.get("th", cfg.entry_threshold)),
            "tp": float(ov.get("tp", cfg.tp_atr_mult)),
            "sl": float(ov.get("sl", cfg.sl_atr_mult)),
            "cd": int(ov.get("cd", cfg.cooldown_bars)),
            "risk": float(ov.get("risk", cfg.risk_pct)),
            "lev": int(ov.get("lev", cfg.leverage_map.get(coin, 20))),
            "min_margin": float(ov.get("min_margin", cfg.min_margin_usd)),
        }

    def _cooldown_ok(self, coin: str) -> bool:
        """Check if cooldown period has elapsed since last exit for this coin."""
        last_exit = self._last_exit_ts.get(coin)
        if last_exit is None:
            return True
        # cooldown_bars × interval_ms (derived from candle_interval setting)
        iv = self.cfg.candle_interval.strip().lower()
        if iv.endswith("m"):
            interval_ms = int(iv[:-1]) * 60 * 1000
        elif iv.endswith("h"):
            interval_ms = int(iv[:-1]) * 60 * 60 * 1000
        else:
            interval_ms = 15 * 60 * 1000
        # Per-coin cooldown override (e.g. xyz:CL may use a different cd than default).
        cd_bars = self._params_for(coin)["cd"]
        cooldown_ms = int(cd_bars) * interval_ms
        return (int(time.time() * 1000) - last_exit) >= cooldown_ms

    def evaluate_all(
        self,
        equity: float,
        open_positions: dict[str, str],
        equity_for_coin: Callable[[str], float] | None = None,
    ) -> list[TradeSignal]:
        """Evaluate all coins and return actionable trade signals.

        Args:
            equity: current TOTAL account equity in USD (across all dex pools).
            open_positions: dict of coin → side for currently open positions.
            equity_for_coin: optional callable(coin) -> float that returns the equity of
                the dex pool the coin belongs to. Used for per-coin position sizing on
                isolated builder-dex pools (HIP-3) so e.g. xyz:CL sizes against the xyz
                pool's $50, not the global $200. If None, the global `equity` is used.

        Returns:
            List of TradeSignal for new entries (may be empty).
        """
        cfg = self.cfg
        signals: list[TradeSignal] = []

        # Update peak equity for drawdown check
        self._peak_equity = max(self._peak_equity, equity)

        # Circuit breaker: halt if drawdown too deep
        if not drawdown_check(equity, self._peak_equity, cfg.max_drawdown_pct):
            self.logger.warning(
                f"[QUANT] Circuit breaker: drawdown {((self._peak_equity - equity) / self._peak_equity * 100):.1f}% "
                f"exceeds {cfg.max_drawdown_pct}% limit. No new trades."
            )
            return []

        # Global consecutive-loss cooldown
        now_ms = int(time.time() * 1000)
        if now_ms < self._global_pause_until_ms:
            remaining_min = (self._global_pause_until_ms - now_ms) / 60000.0
            self.logger.info(
                f"[QUANT] Global cooldown active ({self._consec_losses} consec losses); "
                f"{remaining_min:.0f} min remaining."
            )
            return []

        # Max positions check
        if len(open_positions) >= cfg.max_positions:
            return []

        for coin in cfg.coins:
            # Skip if already in a position
            if coin in open_positions:
                continue

            # Cooldown check
            if not self._cooldown_ok(coin):
                continue

            # Max positions (re-check after each signal added)
            if len(open_positions) + len(signals) >= cfg.max_positions:
                break

            try:
                signal = self._evaluate_coin(coin, equity, open_positions, signals, equity_for_coin)
                if signal is not None:
                    signals.append(signal)
            except Exception as e:
                self.logger.warning(f"[QUANT] Error evaluating {coin}: {e}")

        return signals

    def _evaluate_coin(
        self,
        coin: str,
        equity: float,
        open_positions: dict[str, str],
        pending_signals: list[TradeSignal],
        equity_for_coin: Callable[[str], float] | None = None,
    ) -> TradeSignal | None:
        """Evaluate a single coin for entry signal."""
        cfg = self.cfg
        params = self._params_for(coin)

        # Fetch candles at configured interval (1h by default, validated via walk-forward)
        df_15m = self.api.fetch_candles_snapshot(
            coin, interval=cfg.candle_interval, limit=cfg.candle_limit,
        )
        if df_15m.empty or len(df_15m) < 100:
            return None

        # Compute all factors
        factors = compute_all(df_15m)
        atr_series = compute_atr(df_15m, 14)

        last_idx = len(factors) - 1
        row = factors.iloc[last_idx]

        # Skip if critical factors are NaN
        if pd.isna(row.get("rsi_zscore")) or pd.isna(row.get("adx")):
            return None

        atr_val = float(atr_series.iloc[last_idx])
        if pd.isna(atr_val) or atr_val <= 0:
            return None

        # Detect regime from 1h data (resample is no-op when input already 1h)
        df_1h = _resample_to_1h(df_15m)
        regime = detect_regime(df_1h)

        # Score the current bar
        result = score_bar(
            rsi_z=float(row["rsi_zscore"]),
            bb_pctb=float(row.get("bb_pctb", 0.5)),
            ema_slope_val=float(row.get("ema_slope", 0.0)),
            adx_val=float(row.get("adx", 0.0)),
            plus_di=float(row.get("plus_di", 0.0)),
            minus_di=float(row.get("minus_di", 0.0)),
            atr_ratio_val=float(row.get("atr_ratio", 1.0)),
            vol_ratio_val=float(row.get("vol_ratio", 1.0)),
            roc_val=float(row.get("roc", 0.0)),
            regime=regime,
            entry_threshold=params["th"],
        )

        # No signal if score below threshold
        if result.side is None:
            return None

        # Correlation gate
        if cfg.correlation_gate:
            # Build combined positions: existing + pending signals
            combined = dict(open_positions)
            for sig in pending_signals:
                combined[sig.coin] = sig.side
            if not correlation_check(combined, coin, result.side):
                self.logger.info(
                    f"[QUANT] {coin} {result.side} blocked by correlation gate "
                    f"(score={result.score:+.1f}, regime={regime.value})"
                )
                return None

        # Compute TP/SL and position size (apply per-coin overrides where present).
        entry_price = float(df_15m.iloc[-1]["close"])
        lev = int(params["lev"])
        tp_price, sl_price = compute_tpsl(
            entry_price, atr_val, result.side,
            params["sl"], params["tp"],
        )
        # Per-coin equity routing: builder-dex coins (e.g. xyz:CL) must size against their
        # isolated pool's equity, not against the aggregated total. Default-dex coins use
        # the aggregated equity passed in.
        coin_equity = float(equity)
        if equity_for_coin is not None:
            try:
                v = float(equity_for_coin(coin))
                if v > 0:
                    coin_equity = v
            except Exception:
                pass
        size, margin = compute_position_size(
            coin_equity, entry_price, sl_price,
            params["risk"], lev, cfg.max_margin_pct,
        )

        if size <= 0 or margin < params["min_margin"]:
            return None

        self.logger.info(
            f"[QUANT SIGNAL] {coin} {result.side.upper()} | "
            f"score={result.score:+.1f} regime={regime.value} | "
            f"entry={entry_price:.2f} TP={tp_price:.2f} SL={sl_price:.2f} | "
            f"size={size:.6f} margin=${margin:.2f} lev={lev}x | "
            f"ATR={atr_val:.2f}"
        )

        return TradeSignal(
            coin=coin,
            side=result.side,
            score=result.score,
            regime=regime.value,
            entry_price=entry_price,
            tp_price=tp_price,
            sl_price=sl_price,
            size=size,
            margin=margin,
            leverage=lev,
            atr=atr_val,
            components=result.components,
        )

    def _refresh_wr(self, live_executor) -> tuple[int, int, float] | None:
        """Recompute cumulative wins/losses/pnl from HL fills since launch. Cached 5min.

        Side-effect: also populates `self._wr_by_dex` with a per-dex breakdown:
            { dex_name: (wins, losses, win_pnl, loss_pnl) }
        where dex_name is '' for the default USDC pool and 'xyz'/'flx'/etc for HIP-3 pools.
        """
        if live_executor is None:
            return None
        now_ms = int(time.time() * 1000)
        if self._wr_cache is not None and (now_ms - self._wr_cache_ts) < self._wr_cache_ttl_ms:
            return self._wr_cache
        try:
            fills = live_executor.fetch_fills_by_time(
                start_time_ms=self._wr_start_ms,
                end_time_ms=now_ms,
                aggregate_by_time=False,
            )
        except Exception as e:
            self.logger.debug(f"[QUANT] WR fetch failed: {e}")
            return self._wr_cache  # fall back to last known
        wins = losses = 0
        pnl_sum = 0.0
        # Per-dex buckets: dex → [wins, losses, win_pnl, loss_pnl]
        per_dex: dict[str, list[float]] = {}
        for f in fills or []:
            try:
                cp = f.get("closedPnl")
                if cp is None:
                    continue
                cp_f = float(cp)
                if abs(cp_f) <= 1e-9:
                    continue  # opening fill, not a closed trade
                pnl_sum += cp_f
                # Bucket by dex prefix on the fill's coin field (e.g. 'xyz:CL' → 'xyz').
                fcoin = str(f.get("coin") or "")
                fdex = fcoin.split(":", 1)[0].strip().lower() if ":" in fcoin else ""
                bucket = per_dex.setdefault(fdex, [0.0, 0.0, 0.0, 0.0])
                if cp_f > 0:
                    wins += 1
                    bucket[0] += 1
                    bucket[2] += cp_f
                else:
                    losses += 1
                    bucket[1] += 1
                    bucket[3] += cp_f  # negative
            except Exception:
                continue
        self._wr_cache = (wins, losses, pnl_sum)
        self._wr_cache_ts = now_ms
        # Cast list → tuple for downstream consumers.
        self._wr_by_dex: dict[str, tuple[int, int, float, float]] = {
            d: (int(b[0]), int(b[1]), float(b[2]), float(b[3]))
            for d, b in per_dex.items()
        }
        return self._wr_cache

    def log_status(self, equity: float, open_positions: dict[str, str], live_executor=None) -> None:
        """Log a brief quant status summary, broken down per dex pool (call periodically).

        Emits ONE [QUANT STATUS] line per active dex pool (default USDC pool + each builder
        dex referenced by Config.COINS). All numbers (equity, margin, WR, PnL) come straight
        from Hyperliquid: marginSummary for funds, userFillsByTime for WR/PnL.
        """
        # Refresh WR breakdown (populates self._wr_by_dex as a side effect).
        _ = self._refresh_wr(live_executor)
        wr_by_dex: dict[str, tuple[int, int, float, float]] = getattr(self, "_wr_by_dex", {}) or {}

        # Drawdown (computed on aggregated equity, since peak is tracked aggregated).
        dd_pct = 0.0
        if self._peak_equity > 0:
            dd_pct = (self._peak_equity - equity) / self._peak_equity * 100.0

        # Determine the set of pools to report on, derived from Config.COINS via the executor.
        pool_dexes: list[str] = []
        seen: set[str] = set()
        for c in self.cfg.coins:
            d = c.split(":", 1)[0].strip().lower() if ":" in c else ""
            if d not in seen:
                seen.add(d)
                pool_dexes.append(d)
        if not pool_dexes:
            pool_dexes = [""]

        # Per-dex equity / margin from Hyperliquid (live_executor required).
        states: dict[str, dict] = {}
        if live_executor is not None:
            try:
                states = live_executor.fetch_user_states_all() or {}
            except Exception as e:
                self.logger.debug(f"[QUANT STATUS] fetch_user_states_all failed: {e}")

        # Group open positions by their dex for per-pool position counts.
        pos_by_dex: dict[str, int] = {}
        for pcoin in open_positions.keys():
            d = pcoin.split(":", 1)[0].strip().lower() if ":" in pcoin else ""
            pos_by_dex[d] = pos_by_dex.get(d, 0) + 1

        cooldowns = [c for c in self.cfg.coins if not self._cooldown_ok(c)]

        for d in pool_dexes:
            label = (d.upper() if d else "DEFAULT")
            st = states.get(d) or {}
            ms = (st or {}).get("marginSummary") or {}
            try:
                pool_eq = float(ms.get("accountValue") or 0.0)
            except Exception:
                pool_eq = 0.0
            try:
                pool_mu = float(ms.get("totalMarginUsed") or 0.0)
            except Exception:
                pool_mu = 0.0
            pool_free = max(0.0, pool_eq - pool_mu)

            wins, losses, win_pnl, loss_pnl = wr_by_dex.get(d, (0, 0, 0.0, 0.0))
            total = wins + losses
            net = win_pnl + loss_pnl  # loss_pnl is already negative
            if total > 0:
                wr_pct = wins / total * 100.0
                wr_str = (
                    f"WR={wr_pct:.1f}% ({wins}W/{losses}L) "
                    f"wins=${win_pnl:+.2f} losses=${loss_pnl:+.2f} net=${net:+.2f}"
                )
            else:
                wr_str = "WR=n/a (0 closed)"

            n_pos = pos_by_dex.get(d, 0)
            self.logger.info(
                f"[QUANT STATUS] pool={label:<8} "
                f"equity=${pool_eq:.2f} free=${pool_free:.2f} margin=${pool_mu:.2f} | "
                f"positions={n_pos} | {wr_str}"
            )

        # Aggregate footer (one line) so total drawdown / peak is still visible.
        self.logger.info(
            f"[QUANT STATUS] TOTAL    equity=${equity:.2f} peak=${self._peak_equity:.2f} "
            f"dd={dd_pct:.1f}% | positions={len(open_positions)}/{self.cfg.max_positions} | "
            f"cooldowns={cooldowns}"
        )
