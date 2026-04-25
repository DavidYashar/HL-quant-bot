"""Multi-factor scorer — combines factor outputs into a single trade score.

Score range: -100 (strong short) to +100 (strong long).
Each factor is normalised to [-1, +1] then multiplied by its weight.

The scorer adapts its factor selection based on the current regime:
  RANGING       → heavier mean-reversion (RSI z-score, Bollinger %B)
  TRENDING_*    → heavier momentum/trend (EMA slope, ROC, ADX direction)
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant.regime import Regime


# ────────────────────────────────────────────────────────────
# Factor weights per regime
# ────────────────────────────────────────────────────────────

# Each dict maps factor name → weight.
# Weights are auto-normalised so |sum| = 100.

WEIGHTS_RANGING = {
    "rsi_zscore": 35,     # heavy: mean reversion signal
    "bb_pctb": 30,        # heavy: price vs bands
    "ema_slope": 5,       # light: don't fight trend
    "adx_dir": 5,         # light: direction hint
    "roc": 25,            # moderate: momentum reversal
}

WEIGHTS_TRENDING = {
    "rsi_zscore": 10,     # light: pullback depth (trend-aligned only)
    "bb_pctb": 10,        # light: band continuation
    "ema_slope": 30,      # heavy: trend strength
    "adx_dir": 25,        # heavy: trend direction via +DI/-DI
    "roc": 25,            # heavy: momentum direction
}


# ────────────────────────────────────────────────────────────
# Normalisation: raw factor value → [-1, +1]
# ────────────────────────────────────────────────────────────

def _norm_rsi_zscore(z: float, regime: Regime) -> float:
    """RSI z-score → [-1, +1].

    RANGING: negative z (oversold) → bullish (+), positive z → bearish (-)
    TRENDING: only trend-aligned pullbacks contribute (counter-trend suppressed)
    """
    if regime == Regime.RANGING:
        # Mean reversion: oversold = buy, overbought = sell
        return float(np.clip(-z / 2.5, -1.0, 1.0))
    elif regime == Regime.TRENDING_UP:
        # Only oversold pullbacks → bullish; suppress overbought sell signals
        return float(np.clip(-z / 2.5, 0.0, 1.0))
    else:
        # TRENDING_DOWN: only overbought bounces → bearish; suppress oversold buy
        return float(np.clip(-z / 2.5, -1.0, 0.0))


def _norm_bb_pctb(pctb: float, regime: Regime) -> float:
    """Bollinger %B → [-1, +1].

    RANGING: below 0.2 → bullish, above 0.8 → bearish (reversion)
    TRENDING: riding upper band = bullish continuation, lower = bearish
    """
    if regime == Regime.RANGING:
        # Mean reversion: low %B = buy, high %B = sell
        return float(np.clip((0.5 - pctb) * 2.5, -1.0, 1.0))
    else:
        # Trending: band continuation (high %B = bullish, low %B = bearish)
        return float(np.clip((pctb - 0.5) * 2.0, -1.0, 1.0))


def _norm_ema_slope(slope: float) -> float:
    """EMA slope (%) → [-1, +1]. Positive slope = bullish."""
    # Typical 15m EMA slope: ±0.3%. Normalise so ±0.3 → ±1.0
    return float(np.clip(slope / 0.3, -1.0, 1.0))


def _norm_adx_dir(plus_di: float, minus_di: float, adx_val: float = 20.0) -> float:
    """+DI vs -DI → [-1, +1], gated by ADX strength.

    Low ADX (<15) suppresses signal (noise). Full signal at ADX ≥ 30.
    """
    if adx_val < 15.0:
        return 0.0
    total = plus_di + minus_di
    if total == 0:
        return 0.0
    diff = (plus_di - minus_di) / total  # -1 to +1
    strength = min(1.0, (adx_val - 15.0) / 15.0)  # 0→1 over ADX 15–30
    return float(np.clip(diff * 2.0 * strength, -1.0, 1.0))


def _norm_atr_ratio(ratio: float, regime: Regime) -> float:
    """ATR ratio → [0, 1] confidence multiplier (unsigned).

    RANGING: squeeze (low ratio) = high confidence (breakout imminent)
    TRENDING: expansion (high ratio) = high confidence (trend confirmed)
    """
    if regime == Regime.RANGING:
        return float(np.clip(1.0 - ratio, 0.0, 1.0))
    else:
        return float(np.clip(ratio - 0.8, 0.0, 1.0))


def _norm_vol_ratio(vr: float) -> float:
    """Volume ratio → [0, 1] as a confidence multiplier (unsigned).

    High volume = more confidence in the direction of other factors.
    We return 0–1 range. The sign comes from other factors.
    """
    # >1.5 = notable, >2.0 = strong confirmation
    # We scale so 1.0 → 0.0, 2.0 → 1.0
    return float(np.clip((vr - 1.0), 0.0, 1.0))


def _norm_roc(roc_val: float, regime: Regime) -> float:
    """Rate of Change (%) → [-1, +1].

    RANGING: positive momentum → sell (mean reversion)
    TRENDING: positive momentum → bullish continuation
    """
    if regime == Regime.RANGING:
        return float(np.clip(-roc_val / 1.5, -1.0, 1.0))
    else:
        return float(np.clip(roc_val / 1.5, -1.0, 1.0))


def _norm_funding_z(z: float, regime: Regime) -> float:
    """Funding-rate z-score → [-1, +1].

    Only EXTREME funding (|z| >= 2.0) contributes; below that returns 0.
    Positive funding = longs pay shorts (longs crowded → fade = bearish).
    Negative funding = shorts pay longs (shorts crowded → fade = bullish).

    RANGING: full mean-reversion fade.
    TRENDING_UP: only crowded-shorts (negative z) supports long; suppress sell.
    TRENDING_DOWN: only crowded-longs (positive z) supports short; suppress buy.
    """
    az = abs(z)
    if az < 2.0:
        return 0.0
    # Map |z| in [2.0, 3.5] -> magnitude [0.0, 1.0]
    mag = min(1.0, (az - 2.0) / 1.5)
    raw = -1.0 * mag if z > 0 else mag
    if regime == Regime.RANGING:
        return raw
    if regime == Regime.TRENDING_UP:
        return max(0.0, raw)
    return min(0.0, raw)


# ────────────────────────────────────────────────────────────
# Score result
# ────────────────────────────────────────────────────────────

@dataclass
class ScoreResult:
    """Output of the multi-factor scorer."""
    score: float              # -100 to +100
    regime: Regime
    side: str | None          # "long", "short", or None
    components: dict           # individual factor contributions

    @property
    def strength(self) -> str:
        a = abs(self.score)
        if a >= 60:
            return "strong"
        if a >= 40:
            return "moderate"
        if a >= 25:
            return "weak"
        return "neutral"


# ────────────────────────────────────────────────────────────
# Main scoring function
# ────────────────────────────────────────────────────────────

def score_bar(
    rsi_z: float,
    bb_pctb: float,
    ema_slope_val: float,
    adx_val: float,
    plus_di: float,
    minus_di: float,
    atr_ratio_val: float,
    vol_ratio_val: float,
    roc_val: float,
    regime: Regime,
    entry_threshold: float = 40.0,
    funding_z: float | None = None,
) -> ScoreResult:
    """Score a single bar across all factors.

    Returns ScoreResult with score in [-100, +100] and suggested side.
    Only suggests a side if |score| >= entry_threshold.
    """
    # Pick weights for regime
    if regime == Regime.RANGING:
        weights = WEIGHTS_RANGING
    else:
        weights = WEIGHTS_TRENDING

    # Normalise directional factors
    norms = {
        "rsi_zscore": _norm_rsi_zscore(rsi_z, regime),
        "bb_pctb": _norm_bb_pctb(bb_pctb, regime),
        "ema_slope": _norm_ema_slope(ema_slope_val),
        "adx_dir": _norm_adx_dir(plus_di, minus_di, adx_val),
        "roc": _norm_roc(roc_val, regime),
    }
    # Funding z-score is optional. It is only included if (a) a value is
    # provided and (b) the active weights dict actually weights it.
    # The live WEIGHTS_RANGING / WEIGHTS_TRENDING above intentionally exclude
    # funding_z (it failed to improve walk-forward OOS), so this is a no-op
    # in live; kept here for forward-compat with experimental weight sets.
    weights = dict(weights)
    if (funding_z is not None
            and not (isinstance(funding_z, float) and np.isnan(funding_z))
            and "funding_z" in weights):
        norms["funding_z"] = _norm_funding_z(float(funding_z), regime)
    else:
        weights.pop("funding_z", None)

    # Confidence multipliers (unsigned, [0, 1])
    vol_conf = _norm_vol_ratio(vol_ratio_val)
    atr_conf = _norm_atr_ratio(atr_ratio_val, regime)

    # Weighted sum of directional factors
    total_weight = sum(weights[k] for k in norms)
    raw_score = sum(norms[k] * weights[k] for k in norms)

    # Scale so max possible = 100
    if total_weight > 0:
        raw_score = raw_score / total_weight * 100.0

    # Confidence scaling: base 0.7, boosted by vol + ATR confirmation
    # Range: [0.7, 1.0] — low-confidence signals reduced by up to 30%
    confidence = 0.7 + 0.15 * vol_conf + 0.15 * atr_conf
    raw_score *= confidence

    score = float(np.clip(raw_score, -100.0, 100.0))

    # Build component detail
    components = {}
    for k, v in norms.items():
        components[k] = round(v * weights[k], 2)
    components["vol_conf"] = round(vol_conf, 2)
    components["atr_conf"] = round(atr_conf, 2)
    components["confidence"] = round(confidence, 2)

    # Determine side
    side = None
    if score >= entry_threshold:
        side = "long"
    elif score <= -entry_threshold:
        side = "short"

    return ScoreResult(
        score=round(score, 2),
        regime=regime,
        side=side,
        components=components,
    )


def score_dataframe(
    factors_df: pd.DataFrame,
    regime: Regime,
    entry_threshold: float = 40.0,
) -> list[ScoreResult]:
    """Score every row in a factors DataFrame (from compute_all).

    Returns a list of ScoreResult, one per row.
    """
    results = []
    for i in range(len(factors_df)):
        row = factors_df.iloc[i]
        # Skip rows with NaN in critical factors
        if pd.isna(row.get("rsi_zscore")) or pd.isna(row.get("adx")):
            results.append(ScoreResult(score=0.0, regime=regime, side=None, components={}))
            continue

        results.append(score_bar(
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
            entry_threshold=entry_threshold,
            funding_z=(float(row["funding_zscore"]) if "funding_zscore" in row.index and not pd.isna(row.get("funding_zscore")) else None),
        ))
    return results
