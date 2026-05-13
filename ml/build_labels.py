"""Add forward-return labels to ml/data/features.parquet.

Label semantics:
    fwd_ret_4h    = log(close[t+4] / close[t])     # signed forward 4-hour return
    target_class  = sign(fwd_ret_4h)               # +1 / 0 / -1 for classification
    target_reg    = signed sqrt magnitude          # used as XGB regression target
                  = sign(fwd_ret_4h) * sqrt(|fwd_ret_4h|)
    sample_weight = |fwd_ret_4h|                   # big moves matter more

Sessions / gaps:
    For coins with session gaps (xyz:SP500), we drop rows where any of the
    next 4 bars has zero volume — those are NYSE-closed bars whose close
    just carries the prior price and would create fake "labels".

Output: `ml/data/dataset.parquet` (features + labels, training-ready).

Usage:
    python -m ml.build_labels
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from warehouse import db, reader

DATA_DIR = Path(__file__).resolve().parent / "data"
IN_PATH = DATA_DIR / "features.parquet"
OUT_PATH = DATA_DIR / "dataset.parquet"

FORWARD_BARS = 4  # 4-hour forward window


def _session_mask_no_gaps(coin: str, df: pd.DataFrame) -> pd.Series:
    """For coins with NYSE-style session gaps, drop bars whose forward window
    crosses a closed period.

    We detect closed bars as `volume == 0` in the original candles_1h table.
    If `volume == 0` appears in any of the next FORWARD_BARS bars, drop the
    sample (its forward return would be a stale repeat of the prior close).
    """
    if not coin.startswith("xyz:") or "volume" not in df.columns:
        return pd.Series(True, index=df.index)
    # rolling forward sum of (volume == 0) flags
    vz = (df["volume"] == 0).astype(int)
    fwd_zero = vz.shift(-1).rolling(FORWARD_BARS, min_periods=1).max()
    return fwd_zero == 0


def main() -> None:
    if not IN_PATH.exists():
        raise SystemExit(f"missing {IN_PATH} — run `python -m ml.build_features` first")

    feats = pd.read_parquet(IN_PATH)
    print(f"loaded {len(feats)} feature rows across {feats['coin'].nunique()} coins")

    # Pull volume back from candles_1h to detect zero-volume forward bars for
    # session-gap coins. Cheap: only for the coins we actually need.
    gap_coins = [c for c in feats["coin"].unique() if c.startswith("xyz:")]
    vol_per_coin: dict[str, pd.DataFrame] = {}
    if gap_coins:
        with db.connect() as conn:
            for c in gap_coins:
                cand = reader.load_candles(conn, "candles_1h", c)
                vol_per_coin[c] = cand[["timestamp", "volume"]].rename(columns={"timestamp": "ts"})

    out_parts: list[pd.DataFrame] = []
    for coin, sub in feats.groupby("coin", sort=False):
        sub = sub.sort_values("ts").reset_index(drop=True).copy()
        # forward log return
        fwd_close = sub["close"].shift(-FORWARD_BARS)
        sub["fwd_ret_4h"] = np.log(fwd_close / sub["close"])
        sub["target_class"] = np.sign(sub["fwd_ret_4h"]).fillna(0).astype(int)
        sub["target_reg"] = np.sign(sub["fwd_ret_4h"]) * np.sqrt(sub["fwd_ret_4h"].abs())
        sub["sample_weight"] = sub["fwd_ret_4h"].abs()

        # session-gap mask for xyz coins
        if coin in vol_per_coin:
            sub = sub.merge(vol_per_coin[coin], on="ts", how="left")
            mask = _session_mask_no_gaps(coin, sub)
            dropped = (~mask).sum()
            if dropped:
                print(f"  [{coin}] dropped {dropped} samples whose forward window crosses session gaps")
            sub = sub[mask].drop(columns=["volume"])

        # drop final FORWARD_BARS rows (no forward label)
        sub = sub.dropna(subset=["fwd_ret_4h"]).reset_index(drop=True)
        out_parts.append(sub)

    full = pd.concat(out_parts, ignore_index=True)
    full.to_parquet(OUT_PATH, index=False)

    print(f"\nwrote {len(full)} labelled rows → {OUT_PATH}")
    g = full.groupby("coin").agg(
        n=("ts", "size"),
        long_pct=("target_class", lambda x: (x > 0).mean() * 100),
        short_pct=("target_class", lambda x: (x < 0).mean() * 100),
        flat_pct=("target_class", lambda x: (x == 0).mean() * 100),
        mean_abs_ret=("sample_weight", "mean"),
    )
    print(g.round(3))


if __name__ == "__main__":
    main()
