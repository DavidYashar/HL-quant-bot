"""Per-coin 90d backtest with current LIVE strategy params.

Filters coins by PF >= 1.0 AND trades >= 5.
"""
from __future__ import annotations
import sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperliquid_api import HyperliquidAPI
from quant.backtest import BacktestConfig, run_backtest
from quant.engine import QuantConfig

COINS = ["BTC","ETH","HYPE","SOL","XRP","DOGE","TON","ASTER","TRX","MORPHO",
         "ADA","NEAR","LINK","AVAX","VVV","PUMP","SUI","TAO","BNB","ENA","XPL"]

# Match LIVE params
qcfg = QuantConfig()
ENTRY_THRESHOLD = qcfg.entry_threshold   # 48
TP_MULT = qcfg.tp_atr_mult               # 4.0
SL_MULT = qcfg.sl_atr_mult               # 2.0
RISK_PCT = qcfg.risk_pct                 # 0.5
COOLDOWN = qcfg.cooldown_bars            # 12
LEV_MAP = qcfg.leverage_map
MAX_MARGIN_PCT = qcfg.max_margin_pct     # 30

# 90d of 15m candles ~= 8640. HL caps ~5000 per request, but fetch_candles_snapshot
# may handle pagination; let's try the max it allows.
DAYS = 90
CANDLES_NEEDED = DAYS * 24 * 4   # 8640

api = HyperliquidAPI()

print(f"\n{'═'*78}")
print(f"  PER-COIN 90D BACKTEST (current LIVE params)")
print(f"  thresh={ENTRY_THRESHOLD} TP={TP_MULT}xATR SL={SL_MULT}xATR risk={RISK_PCT}% CD={COOLDOWN}")
print(f"{'═'*78}\n")

# Fetch each coin separately, one-coin backtests so correlation gate is irrelevant
results = []
for coin in COINS:
    try:
        df = api.fetch_candles_snapshot(coin, interval="15m", limit=CANDLES_NEEDED)
        if df is None or df.empty or len(df) < 200:
            print(f"  {coin:<8}: SKIP (only {0 if df is None else len(df)} bars)")
            results.append({"coin": coin, "skip": True, "bars": 0 if df is None else len(df)})
            continue

        bars = len(df)
        days_actual = bars * 15 / 60 / 24

        cfg = BacktestConfig(
            coins=[coin],
            start_equity=1000.0,           # bigger so size>0 even on cheap coins
            risk_pct=RISK_PCT,
            max_margin_pct=MAX_MARGIN_PCT,
            entry_threshold=ENTRY_THRESHOLD,
            sl_atr_mult=SL_MULT,
            tp_atr_mult=TP_MULT,
            leverage_map={coin: LEV_MAP.get(coin, 10)},
            max_positions=1,
            cooldown_bars=COOLDOWN,
            correlation_gate=False,
            bootstrap_candles=bars,
        )

        trades, stats = run_backtest({coin: df}, cfg)

        n = stats.get("total_trades", 0)
        if n == 0:
            print(f"  {coin:<8}: 0 trades over {days_actual:.0f}d")
            results.append({"coin": coin, "trades": 0, "bars": bars, "days": days_actual})
            continue

        wr = stats.get("win_rate", 0)
        pf = stats.get("profit_factor", 0)
        ret = stats.get("total_return_pct", 0)
        dd = stats.get("max_drawdown_pct", 0)
        consec = stats.get("max_consec_losses", 0)
        tpd = stats.get("trades_per_day", 0)

        # Avg duration
        durs = [(t.exit_time - t.entry_time)/60000 for t in trades if t.exit_time]
        avg_dur_min = sum(durs)/max(len(durs),1)

        results.append({
            "coin": coin, "trades": n, "wr": wr, "pf": pf, "ret": ret,
            "dd": dd, "consec": consec, "avg_dur_min": avg_dur_min,
            "tpd": tpd, "days": days_actual, "bars": bars,
        })
        print(f"  {coin:<8}: {n:>3} trades | WR={wr:>5.1f}% PF={pf:>5.2f} | "
              f"ret={ret:>+7.2f}% dd={dd:>5.1f}% | consec={consec} dur={avg_dur_min:.0f}m | {days_actual:.0f}d")
    except Exception as e:
        print(f"  {coin:<8}: ERROR {e}")
        results.append({"coin": coin, "error": str(e)})

# Filter
print(f"\n{'═'*78}\n  FILTER: keep PF>=1.0 AND trades>=5\n{'═'*78}\n")
keep, drop = [], []
for r in results:
    if r.get("error") or r.get("skip"):
        drop.append((r["coin"], "no data"))
        continue
    if r.get("trades", 0) < 5:
        drop.append((r["coin"], f"only {r.get('trades',0)} trades"))
        continue
    if r.get("pf", 0) < 1.0:
        drop.append((r["coin"], f"PF={r.get('pf',0):.2f}"))
        continue
    keep.append(r)

print(f"KEEP ({len(keep)}):")
for r in sorted(keep, key=lambda x: -x.get("pf",0)):
    print(f"  {r['coin']:<8} PF={r['pf']:.2f} WR={r['wr']:.1f}% ret={r['ret']:+.2f}% "
          f"trades={r['trades']} dd={r['dd']:.1f}%")
print(f"\nDROP ({len(drop)}):")
for c, reason in drop:
    print(f"  {c:<8} - {reason}")

# Final coin list
final = [r["coin"] for r in keep]
print(f"\nFinal universe: {final}")
print(f"COINS={','.join(final)}")
