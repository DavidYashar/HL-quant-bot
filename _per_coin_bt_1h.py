"""Per-coin backtest on 1H candles to get longer history (~200 days).

NOTE: This tests the strategy ON 1H TIMEFRAME — different than the live 15m strategy.
Useful for: longer historical sample, regime stability check.
TP/SL multipliers stay the same; ATR is now 1h-based so absolute SL distance is wider.
"""
from __future__ import annotations
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperliquid_api import HyperliquidAPI
from quant.backtest import BacktestConfig, run_backtest
from quant.engine import QuantConfig
import pandas as pd

# Test the dropped + kept coins, with ETH/HYPE forced
COINS = [
    "BTC", "ETH", "HYPE", "SOL", "XRP", "DOGE",
    "TON", "ASTER", "TRX", "MORPHO", "ADA", "NEAR",
    "LINK", "AVAX", "VVV", "PUMP", "SUI", "TAO",
    "BNB", "ENA", "XPL", "PAXG",
]

qcfg = QuantConfig()
ENTRY_THRESHOLD = qcfg.entry_threshold
TP_MULT = qcfg.tp_atr_mult
SL_MULT = qcfg.sl_atr_mult
RISK_PCT = qcfg.risk_pct
COOLDOWN_BARS_15M = qcfg.cooldown_bars   # 12 bars * 15m = 3h
# On 1h candles, equivalent cooldown should be 3h = 3 bars
COOLDOWN_1H = 3
MAX_MARGIN_PCT = qcfg.max_margin_pct

# 1h candles: HL caps at ~5000 → ~208 days
BARS_NEEDED = 5000

# Default leverages for new coin
DEFAULT_LEV = {
    "BTC": 40, "ETH": 25, "HYPE": 10, "SOL": 20, "XRP": 20, "DOGE": 10,
    "TON": 10, "ASTER": 5, "TRX": 10, "MORPHO": 5, "ADA": 10, "NEAR": 10,
    "LINK": 10, "AVAX": 10, "VVV": 3, "PUMP": 10, "SUI": 10, "TAO": 5,
    "BNB": 10, "ENA": 10, "XPL": 10, "PAXG": 10,
}

api = HyperliquidAPI()

print(f"\n{'═'*82}")
print(f"  PER-COIN BACKTEST ON 1H CANDLES")
print(f"  thresh={ENTRY_THRESHOLD} TP={TP_MULT}xATR(1h) SL={SL_MULT}xATR(1h) "
      f"risk={RISK_PCT}% CD={COOLDOWN_1H} bars (3h)")
print(f"{'═'*82}\n")

# In backtest.py, regime is built by resampling from 15m to 1h.
# When entry_tf is 1h, we need to resample to 4h instead. The current backtest
# hardcodes _resample_to_1h. So we'll cheat: feed 1h candles and override the
# resample step by patching. Simpler: just feed 1h candles, regime detect on
# the same series (less ideal but works for relative comparison).

# Workaround: monkeypatch _resample_to_1h to be identity (use same TF for regime)
import quant.backtest as bt
def _identity_resample(df):
    return df.copy().reset_index(drop=True)
bt._resample_to_1h = _identity_resample

results = []
for coin in COINS:
    try:
        df = api.fetch_candles_snapshot(coin, interval="1h", limit=BARS_NEEDED)
        if df is None or df.empty or len(df) < 200:
            print(f"  {coin:<8}: SKIP ({0 if df is None else len(df)} bars)")
            results.append({"coin": coin, "skip": True, "bars": 0 if df is None else len(df)})
            continue

        bars = len(df)
        days = bars / 24

        cfg = BacktestConfig(
            coins=[coin],
            start_equity=1000.0,
            risk_pct=RISK_PCT,
            max_margin_pct=MAX_MARGIN_PCT,
            entry_threshold=ENTRY_THRESHOLD,
            sl_atr_mult=SL_MULT,
            tp_atr_mult=TP_MULT,
            leverage_map={coin: DEFAULT_LEV.get(coin, 10)},
            max_positions=1,
            cooldown_bars=COOLDOWN_1H,
            correlation_gate=False,
            bootstrap_candles=bars,
        )
        trades, stats = run_backtest({coin: df}, cfg)

        n = stats.get("total_trades", 0)
        if n == 0:
            print(f"  {coin:<8}: 0 trades over {days:.0f}d")
            results.append({"coin": coin, "trades": 0, "days": days})
            continue

        wr = stats.get("win_rate", 0)
        pf = stats.get("profit_factor", 0)
        ret = stats.get("total_return_pct", 0)
        dd = stats.get("max_drawdown_pct", 0)
        consec = stats.get("max_consec_losses", 0)
        durs = [(t.exit_time - t.entry_time)/3600000 for t in trades if t.exit_time]
        avg_dur_h = sum(durs)/max(len(durs),1)

        results.append({
            "coin": coin, "trades": n, "wr": wr, "pf": pf, "ret": ret,
            "dd": dd, "consec": consec, "avg_dur_h": avg_dur_h, "days": days,
        })
        print(f"  {coin:<8}: {n:>3} trades | WR={wr:>5.1f}% PF={pf:>5.2f} | "
              f"ret={ret:>+7.2f}% dd={dd:>5.1f}% | consec={consec} dur={avg_dur_h:.1f}h | {days:.0f}d")
    except Exception as e:
        print(f"  {coin:<8}: ERROR {e}")

print(f"\n{'═'*82}\n  FILTER: PF>=1.0 AND trades>=5\n{'═'*82}\n")
keep, drop = [], []
for r in results:
    if r.get("skip") or r.get("trades", 0) < 5:
        drop.append((r["coin"], f"only {r.get('trades',0)} trades"))
        continue
    if r.get("pf", 0) < 1.0:
        drop.append((r["coin"], f"PF={r.get('pf',0):.2f}"))
        continue
    keep.append(r)

print(f"KEEP ({len(keep)}):")
for r in sorted(keep, key=lambda x: -x.get("pf", 0)):
    print(f"  {r['coin']:<8} PF={r['pf']:.2f} WR={r['wr']:.1f}% ret={r['ret']:+.2f}% "
          f"trades={r['trades']} dd={r['dd']:.1f}% over {r['days']:.0f}d")

print(f"\nDROP ({len(drop)}):")
for c, reason in drop:
    print(f"  {c:<8} - {reason}")
