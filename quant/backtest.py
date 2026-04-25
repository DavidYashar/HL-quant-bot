"""Backtest engine for the quant multi-factor strategy.

Runs on historical OHLCV data from Hyperliquid API.
Supports compounding equity, dynamic ATR TP/SL, regime-aware scoring,
correlation gate, and proper statistics.

Usage:
    python -m quant.backtest          # runs backtest on BTC+ETH+HYPE
    python -m quant.backtest --coin BTC --days 90
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

# Add project root so imports work when run as script
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from quant.factors import compute_all, atr as compute_atr
from quant.regime import Regime, detect_regime
from quant.scorer import score_bar
from quant.risk import compute_tpsl, compute_position_size


# ────────────────────────────────────────────────────────────
# Config
# ────────────────────────────────────────────────────────────

@dataclass
class BacktestConfig:
    coins: list[str] = field(default_factory=lambda: ["BTC", "ETH", "HYPE"])
    entry_tf: str = "15m"          # entry timeframe
    regime_tf: str = "1h"          # regime detection timeframe
    start_equity: float = 200.0
    risk_pct: float = 1.0          # risk 1% of equity per trade
    max_margin_pct: float = 30.0   # max 30% equity as margin
    entry_threshold: float = 40.0  # |score| >= this to enter
    sl_atr_mult: float = 1.5
    tp_atr_mult: float = 2.5
    leverage_map: dict = field(default_factory=lambda: {"BTC": 30, "ETH": 25, "HYPE": 20})
    fee_pct: float = 0.035         # 0.035% taker fee (HL)
    max_positions: int = 3         # total open at once
    cooldown_bars: int = 8         # bars to wait after exit before re-entry (same coin)
    correlation_gate: bool = True
    bootstrap_candles: int = 500   # fetch more for warm-up
    be_atr_trigger: float = 0.0    # 0 = disabled. Otherwise: once MFE >= k * ATR_entry,
                                   # ratchet SL to entry_price ("breakeven stop").


# ────────────────────────────────────────────────────────────
# Trade record
# ────────────────────────────────────────────────────────────

@dataclass
class Trade:
    coin: str
    side: str       # "long" or "short"
    entry_price: float
    entry_time: int  # ms timestamp
    tp_price: float
    sl_price: float
    size: float      # coins
    margin: float
    leverage: int
    exit_price: float = 0.0
    exit_time: int = 0
    pnl: float = 0.0
    pnl_pct: float = 0.0
    exit_reason: str = ""    # "TP", "SL"
    score: float = 0.0
    regime: str = ""
    atr_entry: float = 0.0   # ATR at entry bar (for BE-stop trail)
    be_armed: bool = False   # True once BE-stop has ratcheted SL to entry


# ────────────────────────────────────────────────────────────
# Backtest engine
# ────────────────────────────────────────────────────────────

def _resample_to_1h(df_15m: pd.DataFrame) -> pd.DataFrame:
    """Resample 15m OHLCV to 1h for regime detection."""
    df = df_15m.copy()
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


def run_backtest(
    candles: dict[str, pd.DataFrame],
    cfg: BacktestConfig | None = None,
) -> tuple[list[Trade], dict]:
    """Run backtest on historical candle data.

    Args:
        candles: dict mapping coin → 15m OHLCV DataFrame
        cfg: backtest configuration

    Returns:
        (trades, stats) — list of completed trades + summary statistics
    """
    if cfg is None:
        cfg = BacktestConfig()

    equity = cfg.start_equity
    peak_equity = equity
    trades: list[Trade] = []
    open_positions: dict[str, Trade] = {}
    last_exit_bar: dict[str, int] = {}  # cooldown tracking per coin

    # Pre-compute factors + regime for all coins
    factor_data: dict[str, pd.DataFrame] = {}
    regime_data: dict[str, pd.Series] = {}
    atr_data: dict[str, pd.Series] = {}

    for coin in cfg.coins:
        df = candles.get(coin)
        if df is None or len(df) < 100:
            continue

        factors = compute_all(df)
        factor_data[coin] = factors
        atr_data[coin] = compute_atr(df, 14)

        # Build 1h candles for regime
        df_1h = _resample_to_1h(df)
        from quant.regime import regime_series
        regimes_1h = regime_series(df_1h)

        # Map 1h regime back to 15m bars
        # Each 15m bar gets the regime of its enclosing 1h bar
        regime_15m = []
        df_ts = df["timestamp"].values
        h1_ts = df_1h["timestamp"].values
        h1_reg = regimes_1h.values
        h1_idx = 0
        for ts in df_ts:
            while h1_idx < len(h1_ts) - 1 and h1_ts[h1_idx + 1] <= ts:
                h1_idx += 1
            regime_15m.append(h1_reg[h1_idx] if h1_idx < len(h1_reg) else Regime.RANGING)
        regime_data[coin] = pd.Series(regime_15m, index=df.index)

    # Find common bar range (skip warm-up: first 62 bars for indicators)
    warmup = 62
    all_coins = [c for c in cfg.coins if c in factor_data]
    if not all_coins:
        return [], {}

    min_len = min(len(factor_data[c]) for c in all_coins)

    # Simulate bar by bar
    for i in range(warmup, min_len):
        # --- Check open positions for TP/SL ---
        closed_coins = []
        for coin, trade in open_positions.items():
            df = candles[coin]
            bar_high = float(df.iloc[i]["high"])
            bar_low = float(df.iloc[i]["low"])
            bar_ts = int(df.iloc[i]["timestamp"])

            hit_tp = False
            hit_sl = False

            if trade.side == "long":
                if bar_low <= trade.sl_price:
                    hit_sl = True
                elif bar_high >= trade.tp_price:
                    hit_tp = True
            else:  # short
                if bar_high >= trade.sl_price:
                    hit_sl = True
                elif bar_low <= trade.tp_price:
                    hit_tp = True

            if hit_sl:
                trade.exit_price = trade.sl_price
                trade.exit_time = bar_ts
                trade.exit_reason = "SL"
            elif hit_tp:
                trade.exit_price = trade.tp_price
                trade.exit_time = bar_ts
                trade.exit_reason = "TP"

            if hit_sl or hit_tp:
                # Compute PnL
                if trade.side == "long":
                    price_diff = trade.exit_price - trade.entry_price
                else:
                    price_diff = trade.entry_price - trade.exit_price

                gross_pnl = trade.size * price_diff
                fee = trade.size * trade.entry_price * cfg.fee_pct / 100.0
                fee += trade.size * trade.exit_price * cfg.fee_pct / 100.0
                trade.pnl = gross_pnl - fee
                trade.pnl_pct = trade.pnl / trade.margin * 100.0 if trade.margin > 0 else 0.0

                equity += trade.pnl
                peak_equity = max(peak_equity, equity)
                trades.append(trade)
                closed_coins.append(coin)

        for coin in closed_coins:
            del open_positions[coin]
            last_exit_bar[coin] = i  # start cooldown

        # --- Ratchet BE-stop on surviving positions ---
        # Conservative: only arm BE *after* this bar's SL/TP check, so the
        # ratchet takes effect from the NEXT bar onward (avoids intrabar
        # ambiguity about whether SL or BE-trigger hit first).
        if cfg.be_atr_trigger > 0:
            for coin, trade in open_positions.items():
                if trade.be_armed or trade.atr_entry <= 0:
                    continue
                df = candles[coin]
                bar_high = float(df.iloc[i]["high"])
                bar_low = float(df.iloc[i]["low"])
                trigger_dist = cfg.be_atr_trigger * trade.atr_entry
                if trade.side == "long":
                    mfe = bar_high - trade.entry_price
                else:
                    mfe = trade.entry_price - bar_low
                if mfe >= trigger_dist:
                    trade.be_armed = True
                    trade.sl_price = trade.entry_price

        # --- Check for new entries ---
        if equity <= 0:
            break

        for coin in all_coins:
            if coin in open_positions:
                continue
            if coin in last_exit_bar and i - last_exit_bar[coin] < cfg.cooldown_bars:
                continue
            if len(open_positions) >= cfg.max_positions:
                break

            factors = factor_data[coin]
            row = factors.iloc[i]

            # Skip if critical factors are NaN
            if pd.isna(row.get("rsi_zscore")) or pd.isna(row.get("adx")):
                continue

            regime = regime_data[coin].iloc[i]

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
                entry_threshold=cfg.entry_threshold,
                funding_z=(float(row["funding_zscore"]) if "funding_zscore" in row.index and not pd.isna(row.get("funding_zscore")) else None),
            )

            if result.side is None:
                continue

            # Correlation gate
            if cfg.correlation_gate:
                existing_sides = {c: t.side for c, t in open_positions.items()}
                from quant.risk import correlation_check
                if not correlation_check(existing_sides, coin, result.side):
                    continue

            # Compute TP/SL and position size
            entry_price = float(candles[coin].iloc[i]["close"])
            atr_val = float(atr_data[coin].iloc[i])
            if pd.isna(atr_val) or atr_val <= 0:
                continue

            lev = cfg.leverage_map.get(coin, 20)
            tp_price, sl_price = compute_tpsl(entry_price, atr_val, result.side,
                                               cfg.sl_atr_mult, cfg.tp_atr_mult)
            size, margin = compute_position_size(equity, entry_price, sl_price,
                                                  cfg.risk_pct, lev, cfg.max_margin_pct)
            if size <= 0 or margin < 5.0:
                continue

            bar_ts = int(candles[coin].iloc[i]["timestamp"])

            trade = Trade(
                coin=coin,
                side=result.side,
                entry_price=entry_price,
                entry_time=bar_ts,
                tp_price=tp_price,
                sl_price=sl_price,
                size=size,
                margin=margin,
                leverage=lev,
                score=result.score,
                regime=regime.value,
                atr_entry=atr_val,
            )
            open_positions[coin] = trade

    # Close any remaining open positions at last bar
    for coin, trade in open_positions.items():
        df = candles[coin]
        trade.exit_price = float(df.iloc[min_len - 1]["close"])
        trade.exit_time = int(df.iloc[min_len - 1]["timestamp"])
        trade.exit_reason = "EOD"
        if trade.side == "long":
            price_diff = trade.exit_price - trade.entry_price
        else:
            price_diff = trade.entry_price - trade.exit_price
        gross_pnl = trade.size * price_diff
        fee = trade.size * (trade.entry_price + trade.exit_price) * cfg.fee_pct / 100.0
        trade.pnl = gross_pnl - fee
        trade.pnl_pct = trade.pnl / trade.margin * 100.0 if trade.margin > 0 else 0.0
        equity += trade.pnl
        trades.append(trade)

    # Compute statistics
    stats = _compute_stats(trades, cfg.start_equity, equity, peak_equity)
    return trades, stats


def _compute_stats(
    trades: list[Trade],
    start_equity: float,
    final_equity: float,
    peak_equity: float,
) -> dict:
    """Compute backtest statistics."""
    if not trades:
        return {"total_trades": 0}

    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]

    total_return = (final_equity - start_equity) / start_equity * 100.0
    max_dd = (peak_equity - min(final_equity, peak_equity)) / peak_equity * 100.0

    # Track equity curve for proper max drawdown
    eq = start_equity
    peak = eq
    worst_dd = 0.0
    for t in trades:
        eq += t.pnl
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100.0
        worst_dd = max(worst_dd, dd)

    win_rate = len(wins) / len(trades) * 100.0 if trades else 0.0
    avg_win = np.mean(wins) if wins else 0.0
    avg_loss = abs(np.mean(losses)) if losses else 0.0
    profit_factor = sum(wins) / abs(sum(losses)) if losses and sum(losses) != 0 else float('inf')

    # Sharpe (simplified: using trade PnLs, not daily returns)
    pnl_arr = np.array(pnls)
    sharpe = float(pnl_arr.mean() / pnl_arr.std() * np.sqrt(len(trades))) if pnl_arr.std() > 0 else 0.0

    # Consecutive losses
    max_consec_loss = 0
    consec = 0
    for p in pnls:
        if p <= 0:
            consec += 1
            max_consec_loss = max(max_consec_loss, consec)
        else:
            consec = 0

    # Time span
    first_ts = trades[0].entry_time
    last_ts = trades[-1].exit_time or trades[-1].entry_time
    days = max(1, (last_ts - first_ts) / 86400000.0)

    # Regime breakdown
    regime_counts = {}
    for t in trades:
        r = t.regime or "unknown"
        if r not in regime_counts:
            regime_counts[r] = {"total": 0, "wins": 0, "pnl": 0.0}
        regime_counts[r]["total"] += 1
        if t.pnl > 0:
            regime_counts[r]["wins"] += 1
        regime_counts[r]["pnl"] += t.pnl

    return {
        "total_trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(win_rate, 1),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(profit_factor, 2),
        "sharpe": round(sharpe, 2),
        "total_return_pct": round(total_return, 1),
        "start_equity": start_equity,
        "final_equity": round(final_equity, 2),
        "max_drawdown_pct": round(worst_dd, 1),
        "max_consec_losses": max_consec_loss,
        "days": round(days, 1),
        "trades_per_day": round(len(trades) / days, 1),
        "regime_breakdown": regime_counts,
    }


# ────────────────────────────────────────────────────────────
# CLI entry point
# ────────────────────────────────────────────────────────────

def _fetch_candles(coins: list[str], interval: str, limit: int) -> dict[str, pd.DataFrame]:
    """Fetch candles from Hyperliquid API."""
    from hyperliquid_api import HyperliquidAPI
    api = HyperliquidAPI()
    result = {}
    for coin in coins:
        try:
            df = api.fetch_candles_snapshot(coin, interval=interval, limit=limit)
            if not df.empty:
                result[coin] = df
                print(f"  {coin}: {len(df)} bars")
        except Exception as e:
            print(f"  {coin}: FAILED ({e})")
    return result


def main():
    parser = argparse.ArgumentParser(description="Quant Strategy Backtest")
    parser.add_argument("--coins", default="BTC,ETH,HYPE", help="Comma-separated coins")
    parser.add_argument("--threshold", type=float, default=40.0, help="Entry threshold (default 40)")
    parser.add_argument("--equity", type=float, default=200.0, help="Starting equity USD")
    parser.add_argument("--risk", type=float, default=1.0, help="Risk per trade %%")
    parser.add_argument("--sl-mult", type=float, default=1.5, help="SL ATR multiplier")
    parser.add_argument("--tp-mult", type=float, default=2.5, help="TP ATR multiplier")
    parser.add_argument("--limit", type=int, default=500, help="Candles to fetch per coin")
    args = parser.parse_args()

    coins = [c.strip().upper() for c in args.coins.split(",")]
    cfg = BacktestConfig(
        coins=coins,
        start_equity=args.equity,
        risk_pct=args.risk,
        entry_threshold=args.threshold,
        sl_atr_mult=args.sl_mult,
        tp_atr_mult=args.tp_mult,
        bootstrap_candles=args.limit,
    )

    print(f"\n{'═' * 60}")
    print(f"  QUANT BACKTEST — {', '.join(coins)}")
    print(f"  Equity: ${cfg.start_equity}  Risk: {cfg.risk_pct}%  Threshold: {cfg.entry_threshold}")
    print(f"  TP: {cfg.tp_atr_mult}×ATR  SL: {cfg.sl_atr_mult}×ATR")
    print(f"{'═' * 60}\n")

    print("Fetching 15m candles...")
    candles = _fetch_candles(coins, "15m", args.limit)
    if not candles:
        print("No candle data. Exiting.")
        return

    print("\nRunning backtest...")
    t0 = time.time()
    trades, stats = run_backtest(candles, cfg)
    elapsed = time.time() - t0

    # Print results
    print(f"\n{'═' * 60}")
    print(f"  RESULTS ({elapsed:.1f}s)")
    print(f"{'═' * 60}")
    print(f"  Trades:        {stats.get('total_trades', 0)}")
    print(f"  Win Rate:      {stats.get('win_rate', 0):.1f}%  ({stats.get('wins', 0)}W / {stats.get('losses', 0)}L)")
    print(f"  Profit Factor: {stats.get('profit_factor', 0):.2f}")
    print(f"  Sharpe:        {stats.get('sharpe', 0):.2f}")
    print(f"  Avg Win:       ${stats.get('avg_win', 0):.2f}")
    print(f"  Avg Loss:      ${stats.get('avg_loss', 0):.2f}")
    print(f"  Total Return:  {stats.get('total_return_pct', 0):+.1f}%")
    print(f"  Equity:        ${stats.get('start_equity', 0):.2f} → ${stats.get('final_equity', 0):.2f}")
    print(f"  Max Drawdown:  {stats.get('max_drawdown_pct', 0):.1f}%")
    print(f"  Max Consec L:  {stats.get('max_consec_losses', 0)}")
    print(f"  Period:        {stats.get('days', 0):.0f} days ({stats.get('trades_per_day', 0):.1f} trades/day)")

    # Regime breakdown
    rb = stats.get("regime_breakdown", {})
    if rb:
        print(f"\n  {'Regime':<16} {'Trades':>7} {'WR':>7} {'PnL':>10}")
        print(f"  {'─' * 42}")
        for regime, data in rb.items():
            wr = data['wins'] / data['total'] * 100 if data['total'] > 0 else 0
            print(f"  {regime:<16} {data['total']:>7} {wr:>6.1f}% ${data['pnl']:>+9.2f}")

    # Per-coin breakdown
    coin_stats: dict[str, dict] = {}
    for t in trades:
        if t.coin not in coin_stats:
            coin_stats[t.coin] = {"trades": 0, "wins": 0, "pnl": 0.0}
        coin_stats[t.coin]["trades"] += 1
        if t.pnl > 0:
            coin_stats[t.coin]["wins"] += 1
        coin_stats[t.coin]["pnl"] += t.pnl

    if coin_stats:
        print(f"\n  {'Coin':<8} {'Trades':>7} {'WR':>7} {'PnL':>10}")
        print(f"  {'─' * 34}")
        for coin, data in coin_stats.items():
            wr = data['wins'] / data['trades'] * 100 if data['trades'] > 0 else 0
            print(f"  {coin:<8} {data['trades']:>7} {wr:>6.1f}% ${data['pnl']:>+9.2f}")

    # Last 10 trades
    if trades:
        print(f"\n  Last 10 trades:")
        print(f"  {'Coin':<6} {'Side':<6} {'Entry':>10} {'Exit':>10} {'PnL':>9} {'Reason':<4} {'Score':>6} {'Regime':<12}")
        print(f"  {'─' * 67}")
        for t in trades[-10:]:
            print(f"  {t.coin:<6} {t.side:<6} {t.entry_price:>10.2f} {t.exit_price:>10.2f} "
                  f"${t.pnl:>+7.2f} {t.exit_reason:<4} {t.score:>+6.1f} {t.regime:<12}")

    print(f"\n{'═' * 60}\n")


if __name__ == "__main__":
    main()
