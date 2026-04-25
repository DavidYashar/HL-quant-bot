"""Dynamic risk management — ATR-based TP/SL, position sizing, correlation gate.

Key principles:
  - TP/SL scaled to current volatility (ATR), not fixed percentages
  - Position size based on account risk %, not fixed margin %
  - Correlation gate prevents doubling exposure on correlated coins
  - Max drawdown circuit breaker halts trading after excessive losses
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class TradeRisk:
    """Risk parameters for a single trade."""
    tp_price: float
    sl_price: float
    position_size: float    # in coin units
    margin: float           # USD margin required
    leverage: int
    risk_usd: float         # max loss in USD
    reward_usd: float       # expected gain if TP hit
    risk_reward: float      # reward / risk ratio


# ────────────────────────────────────────────────────────────
# Dynamic TP/SL based on ATR
# ────────────────────────────────────────────────────────────

def compute_tpsl(
    entry_price: float,
    atr_val: float,
    side: str,
    sl_atr_mult: float = 1.5,
    tp_atr_mult: float = 2.5,
) -> tuple[float, float]:
    """Compute TP and SL prices based on ATR.

    Returns (tp_price, sl_price).
    """
    sl_dist = atr_val * sl_atr_mult
    tp_dist = atr_val * tp_atr_mult

    if side == "long":
        tp_price = entry_price + tp_dist
        sl_price = entry_price - sl_dist
    else:
        tp_price = entry_price - tp_dist
        sl_price = entry_price + sl_dist

    return tp_price, sl_price


# ────────────────────────────────────────────────────────────
# Position sizing based on account risk %
# ────────────────────────────────────────────────────────────

def compute_position_size(
    equity: float,
    entry_price: float,
    sl_price: float,
    risk_pct: float = 1.0,
    leverage: int = 25,
    max_margin_pct: float = 30.0,
) -> tuple[float, float]:
    """Size position so that a SL hit loses exactly risk_pct of equity.

    Returns (size_in_coins, margin_usd).

    Logic:
      risk_usd = equity * risk_pct / 100
      per_coin_risk = |entry - sl|
      size = risk_usd / per_coin_risk
      margin = size * entry / leverage

    Caps margin at max_margin_pct of equity.
    """
    risk_usd = equity * risk_pct / 100.0
    per_coin_risk = abs(entry_price - sl_price)

    if per_coin_risk <= 0:
        return 0.0, 0.0

    size = risk_usd / per_coin_risk
    margin = size * entry_price / leverage

    # Cap margin
    max_margin = equity * max_margin_pct / 100.0
    if margin > max_margin:
        margin = max_margin
        size = margin * leverage / entry_price

    return size, margin


# ────────────────────────────────────────────────────────────
# Full trade risk computation
# ────────────────────────────────────────────────────────────

def compute_trade_risk(
    equity: float,
    entry_price: float,
    atr_val: float,
    side: str,
    leverage: int = 25,
    risk_pct: float = 1.0,
    max_margin_pct: float = 30.0,
    sl_atr_mult: float = 1.5,
    tp_atr_mult: float = 2.5,
) -> TradeRisk:
    """Compute complete risk parameters for a trade.

    Combines ATR-based TP/SL with risk-based position sizing.
    """
    tp_price, sl_price = compute_tpsl(entry_price, atr_val, side, sl_atr_mult, tp_atr_mult)
    size, margin = compute_position_size(equity, entry_price, sl_price, risk_pct, leverage, max_margin_pct)

    risk_usd = size * abs(entry_price - sl_price)
    reward_usd = size * abs(tp_price - entry_price)
    rr = reward_usd / risk_usd if risk_usd > 0 else 0.0

    return TradeRisk(
        tp_price=round(tp_price, 6),
        sl_price=round(sl_price, 6),
        position_size=size,
        margin=round(margin, 2),
        leverage=leverage,
        risk_usd=round(risk_usd, 2),
        reward_usd=round(reward_usd, 2),
        risk_reward=round(rr, 2),
    )


# ────────────────────────────────────────────────────────────
# Correlation gate
# ────────────────────────────────────────────────────────────

def correlation_check(
    open_positions: dict[str, str],
    new_coin: str,
    new_side: str,
    correlated_pairs: dict[str, list[str]] | None = None,
) -> bool:
    """Check if opening a new position would create excessive correlated exposure.

    Returns True if the trade is ALLOWED, False if it should be blocked.

    Default correlated pairs: BTC↔ETH (highly correlated ~0.85+).
    """
    if correlated_pairs is None:
        correlated_pairs = {
            # Original pairs
            "BTC": ["ETH"],
            "ETH": ["BTC"],
            "SOL": ["ETH"],
            "DOGE": ["XRP"],
            "XRP": ["DOGE"],
            # Alt-L1 cluster (move with each other; news + macro driven)
            "TON":  ["NEAR", "LINK"],
            "NEAR": ["TON", "LINK"],
            "LINK": ["TON", "NEAR"],
            # Small alts cluster (correlated to broader alt risk-on/off)
            "ASTER": ["ENA", "XPL"],
            "ENA":   ["ASTER", "XPL"],
            "XPL":   ["ASTER", "ENA"],
        }

    related = correlated_pairs.get(new_coin, [])
    for coin in related:
        if coin in open_positions:
            existing_side = open_positions[coin]
            # Same direction on correlated coins = doubled exposure → block
            if existing_side == new_side:
                return False

    return True


# ────────────────────────────────────────────────────────────
# Max drawdown circuit breaker
# ────────────────────────────────────────────────────────────

def drawdown_check(
    equity: float,
    peak_equity: float,
    max_drawdown_pct: float = 15.0,
) -> bool:
    """Check if current drawdown exceeds the circuit breaker threshold.

    Returns True if trading is ALLOWED, False if it should be halted.
    """
    if peak_equity <= 0:
        return True
    dd_pct = (peak_equity - equity) / peak_equity * 100.0
    return dd_pct < max_drawdown_pct
