# Quant Bot Architecture, Data Flow, and Math

This document describes the **current quant bot** (the root bot in this repo).
It covers:

- Runtime architecture and threads
- Data flow from Hyperliquid → candle caches → factors → regime → score → trade
- The math behind every factor, the regime detector, the multi-factor scorer,
  ATR-based TP/SL, and risk-based sizing
- Persistence, logging outputs
- The walk-forward validation harness used to choose live parameters
- The Postgres warehouse that backs longer-history backtests and OI logging
- The roadmap for the next upgrades

> Note: This is a technical description of what the code does. It is **not** trading advice.

For the day-to-day commands you'll actually type, see
[docs/commands.md](commands.md).

---

## 1) What the bot does (high level)

The bot runs a **regime-conditional multi-factor strategy** on Hyperliquid
perpetuals. On every scan it asks, per coin:

1. What is the current 1-hour market regime? (`TRENDING_UP`, `TRENDING_DOWN`,
   or `RANGING`)
2. Combine the current values of the active technical factors into a single
   directional score in `[-100, +100]`, using regime-specific factor weights.
3. If `|score| >= entry_threshold` (50), enter long or short with an
   ATR-derived TP and SL and a position size derived from a fixed % equity
   risk per trade.

It can run in:

- **Paper mode** (`PAPER_TRADING=true`) — no real orders, simulated cash.
- **Live mode** (`PAPER_TRADING=false` + `LIVE_TRADING=true`
  + `HL_LIVE_CONFIRM=YES`) — places real market entries plus on-exchange
  position-TP/SL trigger orders.

Live decisions are made on **1H closes**, validated via walk-forward over
~208 days of history (see § 13).

In parallel, every scan the bot writes a **per-coin OI snapshot** into a
local Postgres warehouse (see § 14). This is research data only; it does
not feed the live scorer yet.

---

## 2) Key modules and responsibilities

### Runtime entrypoint

- [main.py](../main.py)
  - Sets up logging.
  - Instantiates `HyperliquidAPI`, `QuantEngine`, and `LiveExecutor`.
  - Bootstraps candles + starts the WebSocket candle stream.
  - Runs background threads:
    - **scan loop** — calls `engine.evaluate_all(...)` every `SCAN_SECONDS`,
      then writes one OI snapshot to Postgres
    - **live exit watcher** — `_check_live_exits()` polls open positions,
      detects TP/SL hits via on-exchange position state, and feeds realised
      PnL back into the engine for consecutive-loss tracking.
    - **status logger** — every 15 scans (or on signals) prints a
      `[QUANT STATUS]` line that includes equity, open positions,
      cumulative win-rate since 19 Apr 2026, and any active cooldowns.

### Configuration

- [config.py](../config.py)
  - Loads `.env` via `dotenv`.
  - Holds connection URLs, the deployed coin universe, leverage map, paper
    sizing knobs, and live safety flags.
  - Postgres credentials (`PG_*`) live in `.env` and are read directly by
    the warehouse modules.

### Hyperliquid connectivity

- [hyperliquid_api.py](../hyperliquid_api.py)
  - `/info metaAndAssetCtxs` — universe, max-leverage, 24h volume / OI.
  - `/info candleSnapshot` — historical OHLCV per coin / interval.
  - `/info fundingHistory` — hourly funding rate per coin (used by the
    warehouse and walk-forward; not currently fed into the live scorer).
  - `/info userFillsByTime` — realised fill history for win-rate accounting.
  - WebSocket subscription for live candle updates.

### Quant pipeline

- [quant/factors.py](../quant/factors.py) — pure indicator math (Wilder RSI,
  Bollinger %B, EMA slope, ADX/+DI/-DI, ATR, ATR ratio, volume ratio, ROC,
  funding z-score). All functions take a DataFrame and return Series of the
  same length.
- [quant/regime.py](../quant/regime.py) — turns 1H ADX + EMA slope into a
  `Regime` enum.
- [quant/scorer.py](../quant/scorer.py) — normalises each factor to
  `[-1, +1]`, applies regime-specific weights, and produces a final score in
  `[-100, +100]` plus an entry side.
- [quant/risk.py](../quant/risk.py) — computes ATR TP/SL distances,
  risk-based position sizing, and a correlation gate.
- [quant/engine.py](../quant/engine.py) — orchestration: per coin fetch
  candles → compute factors → detect regime → score → run gates (cooldown,
  correlation, max-positions, drawdown circuit-breaker, consecutive-loss
  pause, min-margin) → emit `TradeSignal`.
- [quant/backtest.py](../quant/backtest.py) — historical simulator used by
  the param sweep and walk-forward.
- [quant/sweep.py](../quant/sweep.py) — grid search over the param space on
  full history.
- [_walkforward_1h.py](../_walkforward_1h.py) — walk-forward optimiser used
  to validate live params (see § 13).

### Live execution

- [live_execution.py](../live_execution.py)
  - Wraps the Hyperliquid Python SDK (`hyperliquid.exchange.Exchange`,
    `hyperliquid.info.Info`).
  - Preflight checks (keys, `HL_LIVE_CONFIRM=YES`, signed `noop()`).
  - Market entry → confirm `szi != 0` → place grouped position TP/SL trigger
    orders → verify via `frontend_open_orders` (`isPositionTpsl=true`).
  - WATCH fallback if TP/SL placement fails.
  - Equity / fills / closed-PnL helpers used by the engine and status log.

### Warehouse (Postgres)

- [warehouse/](../warehouse/__init__.py)
  - `db.py` — psycopg3 connection helper (reads `PG_*` from `.env`).
  - `schema.py` — DDL for `candles_1h`, `candles_15m`, `funding_1h`,
    `oi_snapshot`, `ingest_log`.
  - `writer.py` — UPSERT helpers (re-runs are idempotent).
  - `reader.py` — DataFrame loaders + coverage summary.
  - `setup_db.py` — one-time DB / role / table creation.
  - `backfill_candles.py`, `backfill_funding.py` — initial history load.
  - `weekly_update.py` — append the last N days; safe to run on a schedule.
  - `snapshot_oi.py` — single OI snapshot from `metaAndAssetCtxs`; called
    once per scan from `main.py` (env-gated, fully fail-safe).
  - `coverage.py` — quick CLI to inspect what's in the warehouse.

---

## 3) Modes and safety gates

### Paper mode

`PAPER_TRADING=true` — no real orders. Bot uses live data for signals and
keeps a local cash + reserved-margin ledger.

### Live mode

`PAPER_TRADING=false` — bot will only **send orders** if `LIVE_TRADING=true`
**and** `HL_LIVE_CONFIRM=YES`. Without those, signals are computed and
logged but not sent ("shadow live").

### Engine-level safety gates (all live)

| Gate | Where | What it does |
|------|-------|--------------|
| Drawdown circuit-breaker | `evaluate_all` | Halts new entries if equity is more than `max_drawdown_pct` (15%) below peak |
| Consecutive-loss cooldown | `record_exit` | After 3 consecutive losing trades, pause new entries for 120 min |
| Per-coin cooldown | `_cooldown_ok` | After exit, wait `cooldown_bars × interval` (3 × 1H = 3h) before re-entering same coin |
| Max positions | engine loop | Cap concurrently open coins at `max_positions` (10) |
| Correlation gate | `correlation_check` | Block a side that would duplicate exposure to a known correlated cluster (e.g. BTC↔ETH, alt-L1s, small-alts) |
| Min margin | `_evaluate_coin` | Reject signals whose computed margin is below `min_margin_usd` (10 USD) — avoids dust on illiquid alts |
| TP/SL verification | `live_execution.py` | After entry, verify both trigger orders exist; otherwise WATCH or close |
| Warehouse fail-safe | `main.py::scan_cycle` | OI snapshot is wrapped in try/except; DB outage cannot break the trading hot path |

---

## 4) Runtime threads and timing

1. **WebSocket thread** (`HyperliquidAPI.start_ws`) — receives candle updates.
2. **WS worker thread** (`ws-candle-worker`) — deduplicates and runs heavy
   strategy callbacks off the WS callback (keeps WS heartbeats responsive).
3. **Scan loop** (`main.py`) — every `SCAN_SECONDS` calls
   `engine.evaluate_all(equity, open_positions)`, acts on signals, then
   writes one OI snapshot row per coin into Postgres.
4. **Live exit watcher** (`main.py::_check_live_exits`) — periodically reads
   on-exchange position state; on disappearance, reads realised PnL via
   `live_executor.fetch_closed_pnl_for_coin(...)` and calls
   `engine.record_exit(coin, pnl=...)` to drive the consec-loss cooldown.
5. **Status logger** — emits `[QUANT STATUS]` with equity, open positions,
   cumulative win-rate, and cooldown state.

Thread safety: the engine guards its mutable state with internal checks; the
candle cache uses `HyperliquidAPI._candle_lock`. Warehouse writes open a
fresh short-lived psycopg3 connection per call; nothing is shared.

---

## 5) Data flow: Hyperliquid → candles → quant pipeline

### 5.1 Universe selection

The bot trades the manual `COINS=…` list from `.env`
(currently `BTC, ETH, HYPE, TON, ASTER, NEAR, LINK, TAO, ENA, XPL`).

If `TOP_N_COINS > 0`, `fetch_meta_and_ctxs()` instead picks the top-N perps
by 24h volume (`dayNtlVlm`) or open interest, depending on `VOLUME_SORT`.

### 5.2 Candle source for live decisions

For each coin, on each scan, the engine **calls `fetch_candles_snapshot(coin,
interval='1h', limit=300)` directly** — it does not depend on the WebSocket
cache for the quant decision (the WS cache is used by other components and
for warm-up). This keeps decisions deterministic and identical to what the
walk-forward backtester saw.

`candle_limit=300` gives ≈12.5 days of 1H bars per scan, which is enough
for the longest factor lookback (RSI z-score over 50 bars + 14-bar warm-up,
ATR ratio over a 50-bar slow window, etc.).

### 5.3 Closed-candle protection

Decisions use `iloc[-1]` of the snapshot returned by `candleSnapshot`.
Hyperliquid returns the in-progress bar only after it has been touched
by trades; for 1H bars this is acceptable noise compared to 15m. If a more
conservative behaviour is wanted later, the engine can be switched to
`iloc[-2]` (last *closed* bar).

---

## 6) Indicator math

All on the 1H entry timeframe. Every function lives in
[quant/factors.py](../quant/factors.py).

### 6.1 Wilder RSI and RSI z-score

Wilder's RSI uses an EMA of gains / losses with $\alpha = 1/period$:

$$
RSI_t = 100 - \frac{100}{1 + \text{EMA}_{\alpha}(\text{gain}) / \text{EMA}_{\alpha}(\text{loss})}
$$

`rsi_zscore` is the z-score of RSI vs its own rolling mean / std over a
50-bar window:

$$
z_t = \frac{RSI_t - \mu_{50}(RSI)}{\sigma_{50}(RSI)}
$$

Positive z = overbought vs *recent* history, negative = oversold.

### 6.2 Bollinger %B

$$
\%B = \frac{close - lower}{upper - lower}, \quad
upper, lower = \mu_{20}(close) \pm 2 \sigma_{20}(close)
$$

`<0` = below lower band, `>1` = above upper band.

### 6.3 EMA slope

$$
\text{slope}\% = \frac{\text{EMA}_{21}(t) - \text{EMA}_{21}(t-5)}{\text{EMA}_{21}(t-5)} \times 100
$$

Positive = uptrend.

### 6.4 ADX, +DI, −DI (Wilder)

Standard ADX with $\alpha = 1/14$. Used both inside the regime detector and
as a directional factor.

### 6.5 ATR and ATR ratio

`ATR(14)` (Wilder) and `atr_ratio = ATR(14) / ATR(50)`:

- `< 0.75` → squeeze (low vol; potential breakout)
- `> 1.25` → expansion (trend confirmed)

### 6.6 Volume ratio

`vol_ratio = volume / SMA20(volume)` — used as an unsigned confidence multiplier.

### 6.7 Rate of Change (ROC)

$$
\text{ROC}\%_t = \frac{close_t - close_{t-10}}{close_{t-10}} \times 100
$$

### 6.8 Funding z-score (research-only, not in live scorer)

For each coin, hourly funding from `/info fundingHistory`, then a 168-bar
(1 week) z-score:

$$
fz_t = \frac{f_t - \mu_{168}(f)}{\sigma_{168}(f)}
$$

The plumbing is in place (factor + scorer normalisation + walk-forward
ingestion + warehouse `funding_1h` table) but the `funding_z` key is **not**
in the live weight dicts because it failed to improve walk-forward OOS in
two configurations (see § 13). Kept for reuse in the future ML scorer.

---

## 7) Regime detection ([quant/regime.py](../quant/regime.py))

On 1H candles:

- Compute `ADX(14)` and `EMA_slope(21, 5)`.
- `ADX >= 25` → trending; `< 20` → ranging; in between → carry forward.
- Trending direction is `TRENDING_UP` if EMA slope > 0 else `TRENDING_DOWN`.

The current bar's regime selects which weight dict the scorer uses.

---

## 8) Multi-factor scorer ([quant/scorer.py](../quant/scorer.py))

### 8.1 Per-regime weights

```text
WEIGHTS_RANGING  = {rsi_zscore:35, bb_pctb:30, ema_slope:5,  adx_dir:5,  roc:25}
WEIGHTS_TRENDING = {rsi_zscore:10, bb_pctb:10, ema_slope:30, adx_dir:25, roc:25}
```

### 8.2 Per-factor normalisation → `[-1, +1]`

Each raw factor is normalised so its sign matches the **trade direction it
implies under the active regime** — e.g. RSI z-score `−2` in `RANGING` maps
to ≈ +0.8 (oversold ⇒ buy), but the same `−2` in `TRENDING_DOWN` is
suppressed (no counter-trend buy).

The trending-regime branches always **suppress counter-trend signals**
(clamp to one side) to avoid fighting the dominant move.

### 8.3 Score aggregation

$$
\text{raw} = \frac{\sum_i w_i \cdot \text{norm}_i}{\sum_i w_i} \times 100
$$

Then a confidence multiplier in `[0.7, 1.0]`:

$$
\text{confidence} = 0.7 + 0.15 \cdot \text{vol\_conf} + 0.15 \cdot \text{atr\_conf}
$$

Final `score = clip(raw × confidence, -100, +100)`. Side = long if
`score >= entry_threshold (50)`, short if `<= -entry_threshold`, else none.

---

## 9) TP/SL math (ATR-based) and position sizing

### 9.1 ATR brackets ([quant/risk.py](../quant/risk.py))

Live params (validated via walk-forward, § 13):
`tp_atr_mult = 4.0`, `sl_atr_mult = 1.75`.

Long:

- `tp_price = entry + ATR × 4.0`
- `sl_price = entry − ATR × 1.75`

Short: signs reversed.

### 9.2 Risk-based sizing

Given `equity`, `entry`, `sl`, `risk_pct = 0.5`, leverage cap, `max_margin_pct`:

$$
\text{risk\_usd} = \text{equity} \times \frac{\text{risk\_pct}}{100} = 0.5\% \cdot \text{equity}
$$

$$
\text{size} = \frac{\text{risk\_usd}}{|entry - sl|}
$$

`margin = size × entry / leverage`, capped at `equity × max_margin_pct%`
(30%). Sizes are rounded down to the per-asset step. Signals with margin
below `min_margin_usd` (10 USD) are dropped.

This means **a worst-case stop-out costs ~0.5% of equity, not a fixed % of
the position**. It's price-aware risk, not price-blind risk.

### 9.3 Live-mode equity and leverage

`equity = marginSummary.accountValue` from `user_state`. Per-coin leverage
from `metaAndAssetCtxs` is capped per `COIN_LEVERAGE_MAP` and an absolute
`LIVE_MAX_LEVERAGE_CAP`.

---

## 10) Order execution and TP/SL placement (live)

1. **Preflight** — keys, `HL_LIVE_CONFIRM=YES`, connectivity, signed `noop()`.
2. **Market entry** — `exchange.market_open(coin, is_buy, size,
   slippage=LIVE_OPEN_SLIPPAGE)`.
3. **Confirm** position via `user_state` until `szi != 0`.
4. **Place TP and SL trigger orders** grouped as `positionTpsl`.
5. **Tick / precision rounding** via SDK helpers; limit prices truncated to
   8 decimals.
6. **Verify** via `frontend_open_orders` that `isPositionTpsl=true` count >= 2.
7. **WATCH fallback** if verification fails (`LIVE_TPSL_ON_FAIL=watch`):
   the bot itself closes the position when price reaches TP/SL.

---

## 11) Exit logic, PnL, reconciliation

### 11.1 Hit detection

- Long TP: `mark >= tp` ; Long SL: `mark <= sl`
- Short TP: `mark <= tp` ; Short SL: `mark >= sl`

### 11.2 PnL formula

Long: `pnl = (exit - entry) × size`. Short: `pnl = (entry - exit) × size`.

### 11.3 Live reconciliation

For each tracked coin, read on-exchange `szi`. If `abs(szi) == 0`, the
position is gone. Realised PnL is read via
`live_executor.fetch_closed_pnl_for_coin(coin, since_ms)` and fed into
`engine.record_exit(coin, pnl=...)`, which drives consecutive-loss
tracking.

### 11.4 Cumulative win-rate (status log)

The engine maintains `_wr_start_ms = 2026-04-19 UTC` (live start) and a
5-min TTL cache. On each status print it calls
`live_executor.fetch_fills_by_time(start_ms, now_ms)` and counts fills with
`abs(closedPnl) > 1e-9`, totalling wins/losses/pnl. This survives restarts
and is sourced from on-exchange truth, not local logs.

---

## 12) Persistence and logging

### 12.1 Status snapshot JSON

Periodic snapshot to `STATUS_JSON_PATH` containing:
- `mode` (paper / live)
- `funds` (cash, margin, equity incl. unrealised)
- `open_positions` with mark + unrealised PnL
- `trades` and `recent_trades`

Atomic write: `path.tmp` → `os.replace(path)`.

### 12.2 Append-only JSONL

- `TRADE_EVENTS_JSONL_PATH` — entry / exit / monitor events
- `STATUS_SNAPSHOTS_JSONL_PATH` — periodic snapshots

### 12.3 Resume

`RESUME_FROM_STATUS_JSON=true` reloads the last snapshot at startup.
Live mode reconciles positions from exchange state; the local ledger is
informational.

### 12.4 Logs

Console + rolling 4-hour log files. Paper → `logs/`, live → `LIVE_LOG_DIR`
(default `live_logs/`).

---

## 13) Walk-forward validation (the harness behind live params)

[_walkforward_1h.py](../_walkforward_1h.py) is the gold standard we use to
prove a parameter set is not over-fit before deploying it.

### 13.1 What it does

1. Fetch ~5000 1H candles per coin (≈208 days) for all 10 deployed coins.
2. (Optionally) merge each coin's hourly funding history onto its candles.
3. Slide a `train=60d / test=14d / step=14d` window across history → 10
   non-overlapping OOS windows.
4. In each *train* window, sweep a 48-combo grid over
   `entry_threshold × tp_atr_mult × sl_atr_mult × cooldown_bars`, requiring
   ≥ 15 trades for a candidate to qualify. Pick the combo with the best IS
   return.
5. Replay that combo on the *test* (out-of-sample) window unchanged.
6. Stitch all OOS windows and report:
   - profitable-window count, avg / sum OOS return, avg PF, avg WR, total
     trades, worst DD;
   - parameter modal stability across windows;
   - **IS → OOS decay** as a fraction of in-sample edge lost — this is the
     overfit thermometer.

### 13.2 Verdicts and current result

| Run | Verdict | Avg OOS / 2wk | Profitable wks | Decay |
|-----|---------|--------------:|---------------:|------:|
| 15m baseline (3 windows) | **FRAGILE** | −2.80% | 1 / 3 | 119% |
| 1H baseline (10 windows) | **OK** | **+2.28%** | **7 / 10** | 85% |
| 1H + funding (heavy weights) | OK (worse) | +1.50% | 7 / 10 | 90% |
| 1H + funding (tuned) | OK (worse) | +1.08% | 7 / 10 | 93% |

**Selected for live deploy:** 1H baseline →
`threshold=50, tp=4.0×ATR, sl=1.75×ATR, cooldown=3 bars (3h)`.
Funding factor was retained in code but excluded from live weights because
both tested wirings degraded OOS.

### 13.3 Future expansion

10 windows is the upper bound from HL's ~5000-bar candle cap. Once the
warehouse (§ 14) has ≥ 12 months of history, the harness will be switched
to read candles + funding from Postgres, doubling the number of OOS windows
and tightening confidence intervals.

---

## 14) Warehouse: Postgres-backed history + OI logging (Step 1 — DONE)

### 14.1 Why

- HL's `candleSnapshot` is capped at ~5000 bars (~208 days of 1H), which
  caps the walk-forward to 10 OOS windows.
- HL **does not expose historical open interest** at all. To use OI as a
  feature later, we must record snapshots ourselves *now*.
- A local DB lets backtests / ML training run without rate-limit pressure
  on the live HL endpoint the trading bot needs.

### 14.2 Tables

All `ts` columns are BIGINT milliseconds since epoch (matches HL native).

| Table | Columns | Source |
|-------|---------|--------|
| `candles_1h` | `coin, ts, o, h, l, c, v` | `/info candleSnapshot` (1H) |
| `candles_15m` | `coin, ts, o, h, l, c, v` | `/info candleSnapshot` (15m, optional) |
| `funding_1h` | `coin, ts, funding_rate, premium` | `/info fundingHistory` |
| `oi_snapshot` | `coin, ts, oi, mark_px, day_ntl_vlm, funding_rate` | `/info metaAndAssetCtxs`, written **every scan** |
| `ingest_log` | `id, source, coin, last_ts, rows, run_at` | written by every load script |

All writes use `ON CONFLICT DO UPDATE` (or `DO NOTHING` for OI), so re-runs
are idempotent.

### 14.3 Initial load (already done on 23 Apr 2026)

| Source | Coins | Rows | Earliest ts |
|--------|------:|-----:|-------------|
| `candles_1h` | 10 | ~50,016 | 2025-09-27 (~209d) |
| `funding_1h` | 10 | ~56,711 | 2025-08-26 (~241d) |
| `oi_snapshot` | 10 | grows by ~10/min while bot runs | — |

### 14.4 Live integration

`main.py::scan_cycle` calls `warehouse.snapshot_oi.snapshot_now(api,
Config.COINS, logger)` once per scan. The call is **fully fail-safe**:
internal try/except catches every exception and logs a warning. A Postgres
outage cannot break the trading loop.

The behaviour is gated by `WAREHOUSE_OI_SNAPSHOT` in `.env` (default `true`).
Set it to `false` to disable without code changes.

### 14.5 Operations

- One-time setup: `python -m warehouse.setup_db` (creates DB + role + tables)
- Initial backfill: `python -m warehouse.backfill_candles 1h 240`
  and `python -m warehouse.backfill_funding 240`
- Weekly append: [warehouse_update.cmd](../warehouse_update.cmd) runs
  `warehouse.weekly_update` — last 10 days of candles + funding, idempotent.
- Inspect: `python -m warehouse.coverage`

The full command cheat sheet lives in [docs/commands.md](commands.md).

### 14.6 Postgres on Windows

Postgres 17 runs as Windows service `postgresql-x64-17` with `StartType=Automatic`,
so it starts on every boot. Nothing to do after a PC restart — `run.cmd` is
all that's needed for the bot.

---

## 15) Configuration quick reference

### Live quant params (set in `QuantConfig`, [quant/engine.py](../quant/engine.py))

| Field | Value | Why |
|-------|-------|-----|
| `candle_interval` | `1h` | 1H beat 15m in walk-forward (52→208d history) |
| `entry_threshold` | `50` | Modal best in WF; below 45 was over-trading |
| `tp_atr_mult` | `4.0` | Modal in 70% of WF windows |
| `sl_atr_mult` | `1.75` | Modal in 70% of WF windows |
| `cooldown_bars` | `3` | 3 × 1H = 3 h re-entry block per coin |
| `risk_pct` | `0.5` | Worst-case stop ≈ 0.5% of equity |
| `max_positions` | `10` | One slot per coin in the universe |
| `max_margin_pct` | `30` | Cap aggregate margin at 30% of equity |
| `max_drawdown_pct` | `15` | Equity circuit breaker |
| `consec_loss_threshold` | `3` | Streak that triggers global pause |
| `consec_loss_cooldown_min` | `120` | Pause length |
| `min_margin_usd` | `10` | Drop dust trades on illiquid alts |
| `correlation_gate` | `True` | BTC↔ETH, alt-L1, small-alt clusters |

### Universe + leverage (from `.env`)

```
COINS=BTC,ETH,HYPE,TON,ASTER,NEAR,LINK,TAO,ENA,XPL
COIN_LEVERAGE_MAP=BTC:40,ETH:25,HYPE:10,TON:10,ASTER:5,NEAR:10,LINK:10,TAO:5,ENA:10,XPL:10
```

### Live safety flags

- `PAPER_TRADING=false` — enable live path
- `LIVE_TRADING=true` — actually send orders
- `HL_LIVE_CONFIRM=YES` — hard confirmation required by preflight
- `LIVE_TPSL_ON_FAIL=watch|close`
- `LIVE_MAX_LEVERAGE_CAP` (default 25)

### Warehouse env

- `PG_HOST` / `PG_PORT` / `PG_DB` / `PG_USER` / `PG_PASSWORD` — bot role
- `PG_ADMIN_USER` / `PG_ADMIN_PASSWORD` — only used by `setup_db.py`
- `WAREHOUSE_OI_SNAPSHOT=true` — enable per-scan OI logging

---

## 16) Operational notes and known edge cases

- **Decisions on 1H closes** — the engine refetches a snapshot per scan, so
  WS lag cannot mis-fire a signal.
- **Rounding** — live size rounded *down* to per-asset step; a too-small
  size is preferred over an exchange rejection.
- **TP/SL verification** — `status=ok` is not trusted; `frontend_open_orders`
  is checked.
- **WATCH mode** — designed for safety: never closes prematurely, only when
  price actually touches TP/SL.
- **Win-rate** — always derived from on-exchange fills since 19 Apr 2026,
  not from local logs; survives restarts.
- **Funding history** — HL exposes hourly funding cleanly; mirrored in
  `funding_1h`.
- **OI logging cadence** — bucketed to the nearest minute so the unique key
  `(coin, ts)` survives accidental double-scans.

---

## 17) Roadmap

### ✅ Step 1 — Postgres warehouse (DONE, 23 Apr 2026)

Schema, backfill, OI snapshotter, weekly cron, fail-safe wiring into
`main.py`. See § 14.

### Step 2 — ML scorer (XGBoost) replacing hand-tuned weights

**Why:** The hand-tuned regime weights work but lose 85% of in-sample edge
out-of-sample (overfit, just less than alternatives). A learned scorer can
discover non-linear factor interactions that a 5-factor weighted sum cannot.

**What:**
- Features: the existing 9 factors + funding z + OI delta (once the
  warehouse has 2–4 weeks of OI history).
- Target: forward 4-bar (4h) return sign, weighted by magnitude.
- Train weekly from Postgres on a rolling 6-month window.
- Wrap inference in `quant/scorer_ml.py`; engine swaps it in via flag.
- Re-validate via walk-forward; only deploy if avg OOS return > current
  baseline AND decay < 70%.

### Step 3 — Risk-parity / volatility-targeting sizer

**Why:** Today `risk_pct=0.5%` is per-trade and price-aware via ATR — but
position **risk contribution** to the portfolio is uneven because some coins
move 3× as much as others on a given day. Risk parity equalises the
*expected* daily P&L variance across positions.

**What:**
- Per coin compute realised daily vol over a rolling window
  (e.g. 30d std of 1H returns × √24, sourced from `candles_1h`).
- Allocate: `target_dollar_vol_per_position = equity × portfolio_vol_target /
  sqrt(N_positions)`; `size = target_dollar_vol / (price × coin_vol)`.
- Honour the per-trade ATR stop as a hard cap.
- Walk-forward this sizer against the current ATR sizer.

### Step 4 — Hyperliquid HIP-3 multi-dex integration (xyz: oil / equities / metals) ✅ DONE

**Status:** Live as of 2026-04-24. Trading `xyz:CL` (WTI crude oil) on the
`xyz` HIP-3 builder dex with a $50 isolated USDC pool.

**What ships in production:**
- `HyperliquidAPI`: `_autoload_dexes_for_coins()` reads `Config.COINS`,
  detects `dex:asset` prefixes, calls `meta` per builder dex, and indexes
  asset_ids using the formula `100000 + perp_dex_index * 10000 + index_in_meta`.
- `LiveExecutor`: passes `perp_dexs=[...]` to both `Info(...)` and
  `Exchange(...)` from the SDK so order placement, cancels, TPSL, and reads
  all natively resolve builder-dex coin names. `fetch_user_state(dex=...)`,
  `fetch_user_states_all()`, `fetch_open_positions()`, `fetch_equity()`, and
  `fetch_funds_summary()` all aggregate across pools. `fetch_equity_for_coin(coin)`
  routes to the correct isolated pool for sizing.
- `Config.COIN_STRATEGY_OVERRIDES`: per-coin params parsed from env
  (`COIN_STRATEGY_OVERRIDES="xyz:CL:th=50,tp=3.5,sl=1.5,cd=3,risk=3.0,lev=20,min_margin=3"`).
  Keys: `th`, `tp`, `sl`, `cd`, `risk`, `lev`, `min_margin`.
- `QuantConfig.per_coin_overrides` + `QuantEngine._params_for(coin)`:
  applies overrides to scoring threshold, TP/SL multipliers, cooldown,
  risk percent, leverage, and minimum margin per trade.
- `QuantEngine.evaluate_all(..., equity_for_coin=...)`: optional callable
  routes per-coin sizing equity. In `main.py`, this is wired to
  `live_executor.fetch_equity_for_coin` so xyz:CL sizes against the xyz
  pool's equity, not the aggregated total.
- Warehouse (`candles_1h`, `funding_1h`, `oi_snapshot`) and ML factors
  work transparently for builder-dex coins — they flow through the same
  `HyperliquidAPI.fetch_*` paths.
- `QuantEngine.log_status()` emits one `[QUANT STATUS] pool=…` line per
  active pool (DEFAULT, XYZ, …) plus a `TOTAL` footer. All numbers
  (equity, free, margin, WR, wins$/losses$/net$) come straight from
  Hyperliquid (`marginSummary` + `userFillsByTime`) — no local PnL math.

**Validation:** Walk-forward on 107.4 days of 1H xyz:CL data found
`th=50, tp=3.5, sl=1.5, cd=3, risk=3.0%, lev=20x` wins **5/7 OOS windows**
with avg +2.13% / window, +14.9% sum (vs baseline crypto params: 2/7 wins,
+0.61%/window). 71 trades, PF 1.34, WR 39.4%, max DD 23.0% in-sample.

---

## 18) Suggested reading

See [docs/hyperliquid-docs-links.md](hyperliquid-docs-links.md) for the
official Hyperliquid API and order-type references.
# Quant Bot Architecture, Data Flow, and Math

This document describes the **current quant bot** (the root bot in this repo).
It covers:

- Runtime architecture and threads
- Data flow from Hyperliquid â†’ candle caches â†’ factors â†’ regime â†’ score â†’ trade
- The math behind every factor, the regime detector, the multi-factor scorer,
  ATR-based TP/SL, and risk-based sizing
- Persistence, logging outputs
- The walk-forward validation harness used to choose live parameters
- The roadmap for the next four upgrades

> Note: This is a technical description of what the code does. It is **not** trading advice.

---

## 1) What the bot does (high level)

The bot runs a **regime-conditional multi-factor strategy** on Hyperliquid
perpetuals. On every scan it asks, per coin:

1. What is the current 1-hour market regime? (`TRENDING_UP`, `TRENDING_DOWN`,
   or `RANGING`)
2. Combine the current values of nine technical factors into a single
   directional score in `[-100, +100]`, using regime-specific factor weights.
3. If `|score| >= entry_threshold` (50), enter long or short with an
   ATR-derived TP and SL and a position size derived from a fixed % equity
   risk per trade.

It can run in:

- **Paper mode** (`PAPER_TRADING=true`) â€” no real orders, simulated cash.
- **Live mode** (`PAPER_TRADING=false` + `LIVE_TRADING=true`
  + `HL_LIVE_CONFIRM=YES`) â€” places real market entries plus on-exchange
  position-TP/SL trigger orders.

Live decisions are made on **1H closes**, validated via walk-forward over
~208 days of history (see Â§ 13).

---

## 2) Key modules and responsibilities

### Runtime entrypoint

- [main.py](../main.py)
  - Sets up logging.
  - Instantiates `HyperliquidAPI`, `QuantEngine`, and `LiveExecutor`.
  - Bootstraps candles + starts the WebSocket candle stream.
  - Runs background threads:
    - **scan loop** â€” calls `engine.evaluate_all(...)` every `SCAN_SECONDS`
    - **live exit watcher** â€” `_check_live_exits()` polls open positions,
      detects TP/SL hits via on-exchange position state, and feeds realised
      PnL back into the engine for consecutive-loss tracking.
    - **status logger** â€” every 15 scans (or on signals) prints a
      `[QUANT STATUS]` line that includes equity, open positions,
      cumulative win-rate since 19 Apr 2026, and any active cooldowns.

### Configuration

- [config.py](../config.py)
  - Loads `.env` via `dotenv`.
  - Holds connection URLs, the deployed coin universe, leverage map, paper
    sizing knobs, and live safety flags.

### Hyperliquid connectivity

- [hyperliquid_api.py](../hyperliquid_api.py)
  - `/info metaAndAssetCtxs` â€” universe, max-leverage, 24h volume / OI.
  - `/info candleSnapshot` â€” historical OHLCV per coin / interval.
  - `/info fundingHistory` â€” hourly funding rate per coin (used by walk-forward
    research; not currently fed into the live scorer).
  - `/info userFillsByTime` â€” realised fill history for win-rate accounting.
  - WebSocket subscription for live candle updates.

### Quant pipeline

- [quant/factors.py](../quant/factors.py) â€” pure indicator math (Wilder RSI,
  Bollinger %B, EMA slope, ADX/+DI/-DI, ATR, ATR ratio, volume ratio, ROC,
  funding z-score). All functions take a DataFrame and return Series of the
  same length.
- [quant/regime.py](../quant/regime.py) â€” turns 1H ADX + EMA slope into a
  `Regime` enum.
- [quant/scorer.py](../quant/scorer.py) â€” normalises each factor to
  `[-1, +1]`, applies regime-specific weights, and produces a final score in
  `[-100, +100]` plus an entry side.
- [quant/risk.py](../quant/risk.py) â€” computes ATR TP/SL distances,
  risk-based position sizing, and a correlation gate that prevents stacking
  obviously co-moving coins on the same side.
- [quant/engine.py](../quant/engine.py) â€” orchestration: per coin fetch
  candles â†’ compute factors â†’ detect regime â†’ score â†’ run gates (cooldown,
  correlation, max-positions, drawdown circuit-breaker, consecutive-loss
  pause, min-margin) â†’ emit `TradeSignal`.
- [quant/backtest.py](../quant/backtest.py) â€” historical simulator used by
  the param sweep and walk-forward.
- [quant/sweep.py](../quant/sweep.py) â€” grid search over the param space on
  full history.
- [_walkforward_1h.py](../_walkforward_1h.py) â€” walk-forward optimiser used
  to validate live params (see Â§ 13).

### Live execution

- [live_execution.py](../live_execution.py)
  - Wraps the Hyperliquid Python SDK (`hyperliquid.exchange.Exchange`,
    `hyperliquid.info.Info`).
  - Preflight checks (keys, `HL_LIVE_CONFIRM=YES`, signed `noop()`).
  - Market entry â†’ confirm `szi != 0` â†’ place grouped position TP/SL trigger
    orders â†’ verify via `frontend_open_orders` (`isPositionTpsl=true`).
  - WATCH fallback if TP/SL placement fails.
  - Equity / fills / closed-PnL helpers used by the engine and status log.

---

## 3) Modes and safety gates

### Paper mode

`PAPER_TRADING=true` â€” no real orders. Bot uses live data for signals and
keeps a local cash + reserved-margin ledger.

### Live mode

`PAPER_TRADING=false` â€” bot will only **send orders** if `LIVE_TRADING=true`
**and** `HL_LIVE_CONFIRM=YES`. Without those, signals are computed and
logged but not sent ("shadow live").

### Engine-level safety gates (all live)

| Gate | Where | What it does |
|------|-------|--------------|
| Drawdown circuit-breaker | `evaluate_all` | Halts new entries if equity is more than `max_drawdown_pct` (15%) below peak |
| Consecutive-loss cooldown | `record_exit` | After 3 consecutive losing trades, pause new entries for 120 min |
| Per-coin cooldown | `_cooldown_ok` | After exit, wait `cooldown_bars Ã— interval` (3 Ã— 1H = 3h) before re-entering same coin |
| Max positions | engine loop | Cap concurrently open coins at `max_positions` (10) |
| Correlation gate | `correlation_check` | Block a side that would duplicate exposure to a known correlated cluster (e.g. BTCâ†”ETH, alt-L1s, small-alts) |
| Min margin | `_evaluate_coin` | Reject signals whose computed margin is below `min_margin_usd` (10 USD) â€” avoids dust on illiquid alts |
| TP/SL verification | `live_execution.py` | After entry, verify both trigger orders exist; otherwise WATCH or close |

---

## 4) Runtime threads and timing

1. **WebSocket thread** (`HyperliquidAPI.start_ws`) â€” receives candle updates.
2. **WS worker thread** (`ws-candle-worker`) â€” deduplicates and runs heavy
   strategy callbacks off the WS callback (keeps WS heartbeats responsive).
3. **Scan loop** (`main.py`) â€” every `SCAN_SECONDS` calls
   `engine.evaluate_all(equity, open_positions)` and acts on returned signals.
4. **Live exit watcher** (`main.py::_check_live_exits`) â€” periodically reads
   on-exchange position state; on disappearance, reads realised PnL via
   `live_executor.fetch_closed_pnl_for_coin(...)` and calls
   `engine.record_exit(coin, pnl=...)` to drive the consec-loss cooldown.
5. **Status logger** â€” emits `[QUANT STATUS]` with equity, open positions,
   cumulative win-rate, and cooldown state.

Thread safety: the engine guards its mutable state with internal checks; the
candle cache uses `HyperliquidAPI._candle_lock`.

---

## 5) Data flow: Hyperliquid â†’ candles â†’ quant pipeline

### 5.1 Universe selection

The bot trades the manual `COINS=â€¦` list from `.env`
(currently `BTC, ETH, HYPE, TON, ASTER, NEAR, LINK, TAO, ENA, XPL`).

If `TOP_N_COINS > 0`, `fetch_meta_and_ctxs()` instead picks the top-N perps
by 24h volume (`dayNtlVlm`) or open interest, depending on `VOLUME_SORT`.

### 5.2 Candle source for live decisions

For each coin, on each scan, the engine **calls `fetch_candles_snapshot(coin,
interval='1h', limit=300)` directly** â€” it does not depend on the WebSocket
cache for the quant decision (the WS cache is used by other components and
for warm-up). This keeps decisions deterministic and identical to what the
walk-forward backtester saw.

`candle_limit=300` gives â‰ˆ12.5 days of 1H bars per scan, which is enough
for the longest factor lookback (RSI z-score over 50 bars + 14-bar warm-up,
ATR ratio over a 50-bar slow window, etc.).

### 5.3 Closed-candle protection

Decisions use `iloc[-1]` of the snapshot returned by `candleSnapshot`.
Hyperliquid returns the in-progress bar only after it has been touched
by trades; for 1H bars this is acceptable noise compared to 15m. If a more
conservative behaviour is wanted later, the engine can be switched to
`iloc[-2]` (last *closed* bar).

---

## 6) Indicator math

All on the 1H entry timeframe. Every function lives in
[quant/factors.py](../quant/factors.py).

### 6.1 Wilder RSI and RSI z-score

Wilder's RSI uses an EMA of gains / losses with $\alpha = 1/period$:

$$
RSI_t = 100 - \frac{100}{1 + \text{EMA}_{\alpha}(\text{gain}) / \text{EMA}_{\alpha}(\text{loss})}
$$

`rsi_zscore` is the z-score of RSI vs its own rolling mean / std over a
50-bar window:

$$
z_t = \frac{RSI_t - \mu_{50}(RSI)}{\sigma_{50}(RSI)}
$$

Positive z = overbought vs *recent* history, negative = oversold.

### 6.2 Bollinger %B

$$
\%B = \frac{close - lower}{upper - lower}, \quad
upper, lower = \mu_{20}(close) \pm 2 \sigma_{20}(close)
$$

`<0` = below lower band, `>1` = above upper band.

### 6.3 EMA slope

$$
\text{slope}\% = \frac{\text{EMA}_{21}(t) - \text{EMA}_{21}(t-5)}{\text{EMA}_{21}(t-5)} \times 100
$$

Positive = uptrend.

### 6.4 ADX, +DI, âˆ’DI (Wilder)

Standard ADX with $\alpha = 1/14$. Used both inside the regime detector and
as a directional factor.

### 6.5 ATR and ATR ratio

`ATR(14)` (Wilder) and `atr_ratio = ATR(14) / ATR(50)`:

- `< 0.75` â†’ squeeze (low vol; potential breakout)
- `> 1.25` â†’ expansion (trend confirmed)

### 6.6 Volume ratio

`vol_ratio = volume / SMA20(volume)` â€” used as an unsigned confidence multiplier.

### 6.7 Rate of Change (ROC)

$$
\text{ROC}\%_t = \frac{close_t - close_{t-10}}{close_{t-10}} \times 100
$$

### 6.8 Funding z-score (research-only, not in live scorer)

For each coin, hourly funding from `/info fundingHistory`, then a 168-bar
(1 week) z-score:

$$
fz_t = \frac{f_t - \mu_{168}(f)}{\sigma_{168}(f)}
$$

The plumbing is in place (factor + scorer normalisation + walk-forward
ingestion) but the `funding_z` key is **not** in the live weight dicts
because it failed to improve walk-forward OOS in two configurations
(see Â§ 13). Kept for reuse in the future ML scorer.

---

## 7) Regime detection ([quant/regime.py](../quant/regime.py))

On 1H candles:

- Compute `ADX(14)` and `EMA_slope(21, 5)`.
- `ADX >= 25` â†’ trending; `< 20` â†’ ranging; in between â†’ carry forward.
- Trending direction is `TRENDING_UP` if EMA slope > 0 else `TRENDING_DOWN`.

The current bar's regime selects which weight dict the scorer uses.

---

## 8) Multi-factor scorer ([quant/scorer.py](../quant/scorer.py))

### 8.1 Per-regime weights

```text
WEIGHTS_RANGING  = {rsi_zscore:35, bb_pctb:30, ema_slope:5,  adx_dir:5,  roc:25}
WEIGHTS_TRENDING = {rsi_zscore:10, bb_pctb:10, ema_slope:30, adx_dir:25, roc:25}
```

### 8.2 Per-factor normalisation â†’ `[-1, +1]`

Each raw factor is normalised so its sign matches the **trade direction it
implies under the active regime** â€” e.g. RSI z-score `âˆ’2` in `RANGING` maps
to â‰ˆ +0.8 (oversold â‡’ buy), but the same `âˆ’2` in `TRENDING_DOWN` is
suppressed (no counter-trend buy).

The trending-regime branches always **suppress counter-trend signals**
(clamp to one side) to avoid fighting the dominant move.

### 8.3 Score aggregation

$$
\text{raw} = \frac{\sum_i w_i \cdot \text{norm}_i}{\sum_i w_i} \times 100
$$

Then a confidence multiplier in `[0.7, 1.0]`:

$$
\text{confidence} = 0.7 + 0.15 \cdot \text{vol\_conf} + 0.15 \cdot \text{atr\_conf}
$$

Final `score = clip(raw Ã— confidence, -100, +100)`. Side = long if
`score >= entry_threshold (50)`, short if `<= -entry_threshold`, else none.

---

## 9) TP/SL math (ATR-based) and position sizing

### 9.1 ATR brackets ([quant/risk.py](../quant/risk.py))

Live params (validated via walk-forward, Â§ 13):
`tp_atr_mult = 4.0`, `sl_atr_mult = 1.75`.

Long:

- `tp_price = entry + ATR Ã— 4.0`
- `sl_price = entry âˆ’ ATR Ã— 1.75`

Short: signs reversed.

### 9.2 Risk-based sizing

Given `equity`, `entry`, `sl`, `risk_pct = 0.5`, leverage cap, `max_margin_pct`:

$$
\text{risk\_usd} = \text{equity} \times \frac{\text{risk\_pct}}{100} = 0.5\% \cdot \text{equity}
$$

$$
\text{size} = \frac{\text{risk\_usd}}{|entry - sl|}
$$

`margin = size Ã— entry / leverage`, capped at `equity Ã— max_margin_pct%`
(30%). Sizes are rounded down to the per-asset step. Signals with margin
below `min_margin_usd` (10 USD) are dropped.

This means **a worst-case stop-out costs ~0.5% of equity, not a fixed % of
the position**. It's price-aware risk, not price-blind risk.

### 9.3 Live-mode equity and leverage

`equity = marginSummary.accountValue` from `user_state`. Per-coin leverage
from `metaAndAssetCtxs` is capped per `COIN_LEVERAGE_MAP` and an absolute
`LIVE_MAX_LEVERAGE_CAP`.

---

## 10) Order execution and TP/SL placement (live)

1. **Preflight** â€” keys, `HL_LIVE_CONFIRM=YES`, connectivity, signed `noop()`.
2. **Market entry** â€” `exchange.market_open(coin, is_buy, size,
   slippage=LIVE_OPEN_SLIPPAGE)`.
3. **Confirm** position via `user_state` until `szi != 0`.
4. **Place TP and SL trigger orders** grouped as `positionTpsl`.
5. **Tick / precision rounding** via SDK helpers; limit prices truncated to
   8 decimals.
6. **Verify** via `frontend_open_orders` that `isPositionTpsl=true` count >= 2.
7. **WATCH fallback** if verification fails (`LIVE_TPSL_ON_FAIL=watch`):
   the bot itself closes the position when price reaches TP/SL.

---

## 11) Exit logic, PnL, reconciliation

### 11.1 Hit detection

- Long TP: `mark >= tp` ; Long SL: `mark <= sl`
- Short TP: `mark <= tp` ; Short SL: `mark >= sl`

### 11.2 PnL formula

Long: `pnl = (exit - entry) Ã— size`. Short: `pnl = (entry - exit) Ã— size`.

### 11.3 Live reconciliation

For each tracked coin, read on-exchange `szi`. If `abs(szi) == 0`, the
position is gone. Realised PnL is read via
`live_executor.fetch_closed_pnl_for_coin(coin, since_ms)` and fed into
`engine.record_exit(coin, pnl=...)`, which drives consecutive-loss
tracking.

### 11.4 Cumulative win-rate (status log)

The engine maintains `_wr_start_ms = 2026-04-19 UTC` (live start) and a 5-min
TTL cache. On each status print it calls
`live_executor.fetch_fills_by_time(start_ms, now_ms)` and counts fills with
`abs(closedPnl) > 1e-9`, totalling wins/losses/pnl. This survives restarts
and is sourced from on-exchange truth, not local logs.

---

## 12) Persistence and logging

### 12.1 Status snapshot JSON

Periodic snapshot to `STATUS_JSON_PATH` containing:
- `mode` (paper / live)
- `funds` (cash, margin, equity incl. unrealised)
- `open_positions` with mark + unrealised PnL
- `trades` and `recent_trades`

Atomic write: `path.tmp` â†’ `os.replace(path)`.

### 12.2 Append-only JSONL

- `TRADE_EVENTS_JSONL_PATH` â€” entry / exit / monitor events
- `STATUS_SNAPSHOTS_JSONL_PATH` â€” periodic snapshots

### 12.3 Resume

`RESUME_FROM_STATUS_JSON=true` reloads the last snapshot at startup.
Live mode reconciles positions from exchange state; the local ledger is
informational.

### 12.4 Logs

Console + rolling 4-hour log files. Paper â†’ `logs/`, live â†’ `LIVE_LOG_DIR`
(default `live_logs/`).

---

## 13) Walk-forward validation (the harness behind live params)

[_walkforward_1h.py](../_walkforward_1h.py) is the gold standard we use to
prove a parameter set is not over-fit before deploying it.

### 13.1 What it does

1. Fetch ~5000 1H candles per coin (â‰ˆ208 days) for all 10 deployed coins.
2. (Optionally) merge each coin's hourly funding history onto its candles.
3. Slide a `train=60d / test=14d / step=14d` window across history â†’ 10
   non-overlapping OOS windows.
4. In each *train* window, sweep a 48-combo grid over
   `entry_threshold Ã— tp_atr_mult Ã— sl_atr_mult Ã— cooldown_bars`, requiring
   â‰¥ 15 trades for a candidate to qualify. Pick the combo with the best IS
   return.
5. Replay that combo on the *test* (out-of-sample) window unchanged.
6. Stitch all OOS windows and report:
   - profitable-window count, avg / sum OOS return, avg PF, avg WR, total
     trades, worst DD;
   - parameter modal stability across windows;
   - **IS â†’ OOS decay** as a fraction of in-sample edge lost â€” this is the
     overfit thermometer.

### 13.2 Verdicts and current result

| Run | Verdict | Avg OOS / 2wk | Profitable wks | Decay |
|-----|---------|--------------:|---------------:|------:|
| 15m baseline (3 windows) | **FRAGILE** | âˆ’2.80% | 1 / 3 | 119% |
| 1H baseline (10 windows) | **OK** | **+2.28%** | **7 / 10** | 85% |
| 1H + funding (heavy weights) | OK (worse) | +1.50% | 7 / 10 | 90% |
| 1H + funding (tuned) | OK (worse) | +1.08% | 7 / 10 | 93% |

**Selected for live deploy:** 1H baseline â†’
`threshold=50, tp=4.0Ã—ATR, sl=1.75Ã—ATR, cooldown=3 bars (3h)`.
Funding factor was retained in code but excluded from live weights because
both tested wirings degraded OOS.

### 13.3 Caveat

10 walk-forward windows is the upper bound from HL's ~5000-bar candle
limit. Statistical confidence will improve as we accumulate our own
historical data in the warehouse (next-step #1).

---

## 14) Configuration quick reference

### Live quant params (set in `QuantConfig`, [quant/engine.py](../quant/engine.py))

| Field | Value | Why |
|-------|-------|-----|
| `candle_interval` | `1h` | 1H beat 15m in walk-forward (52â†’208d history) |
| `entry_threshold` | `50` | Modal best in WF; below 45 was over-trading |
| `tp_atr_mult` | `4.0` | Modal in 70% of WF windows |
| `sl_atr_mult` | `1.75` | Modal in 70% of WF windows |
| `cooldown_bars` | `3` | 3 Ã— 1H = 3 h re-entry block per coin |
| `risk_pct` | `0.5` | Worst-case stop â‰ˆ 0.5% of equity |
| `max_positions` | `10` | One slot per coin in the universe |
| `max_margin_pct` | `30` | Cap aggregate margin at 30% of equity |
| `max_drawdown_pct` | `15` | Equity circuit breaker |
| `consec_loss_threshold` | `3` | Streak that triggers global pause |
| `consec_loss_cooldown_min` | `120` | Pause length |
| `min_margin_usd` | `10` | Drop dust trades on illiquid alts |
| `correlation_gate` | `True` | BTCâ†”ETH, alt-L1, small-alt clusters |

### Universe + leverage (from `.env`)

```
COINS=BTC,ETH,HYPE,TON,ASTER,NEAR,LINK,TAO,ENA,XPL
COIN_LEVERAGE_MAP=BTC:40,ETH:25,HYPE:10,TON:10,ASTER:5,NEAR:10,LINK:10,TAO:5,ENA:10,XPL:10
```

### Live safety flags

- `PAPER_TRADING=false` â€” enable live path
- `LIVE_TRADING=true` â€” actually send orders
- `HL_LIVE_CONFIRM=YES` â€” hard confirmation required by preflight
- `LIVE_TPSL_ON_FAIL=watch|close`
- `LIVE_MAX_LEVERAGE_CAP` (default 25)

---

## 15) Operational notes and known edge cases

- **Decisions on 1H closes** â€” the engine refetches a snapshot per scan, so
  WS lag cannot mis-fire a signal.
- **Rounding** â€” live size rounded *down* to per-asset step; a too-small
  size is preferred over an exchange rejection.
- **TP/SL verification** â€” `status=ok` is not trusted; `frontend_open_orders`
  is checked.
- **WATCH mode** â€” designed for safety: never closes prematurely, only when
  price actually touches TP/SL.
- **Win-rate** â€” always derived from on-exchange fills since 19 Apr 2026,
  not from local logs; survives restarts.
- **Funding history** â€” HL exposes hourly funding cleanly. **Historical OI
  is not exposed** â€” to use OI as a feature we must log snapshots ourselves
  going forward (next-step #1).

---

## 16) Roadmap â€” next four steps

These are queued, in priority order. Each delivers either better data,
better signal, or better risk allocation.

### Step 1 â€” Postgres candle + OI warehouse

**Why:** Walk-forward is currently capped at 10 windows (~208 days of HL
history). Historical OI is not available at all. We need our own warehouse
to (a) gain longer history for stronger walk-forward, and (b) start
recording per-coin OI snapshots that *will* become a usable backtest
feature in 2â€“4 weeks.

**What:**
- Postgres tables: `candles_1h(coin, ts, ohlcv)`, `funding_1h(coin, ts, rate)`,
  `oi_snapshot(coin, ts, oi)`.
- Weekly cron: append the last 7 days of HL candles + funding; snapshot OI
  every scan.
- Backtester reads from Postgres instead of `fetch_candles_snapshot` when
  the table covers the requested window.

### Step 2 â€” ML scorer (XGBoost) replacing hand-tuned weights

**Why:** The hand-tuned regime weights work but lose 85% of in-sample edge
out-of-sample (overfit, just less than alternatives). A learned scorer can
discover non-linear factor interactions that a 5-factor weighted sum cannot.

**What:**
- Features: the existing 9 factors + funding z + OI delta (from Step 1).
- Target: forward 4-bar (4h) return sign, weighted by magnitude.
- Train weekly from Postgres on rolling 6-month window.
- Wrap inference in `quant/scorer_ml.py`; engine swaps it in via flag.
- Re-validate via walk-forward; only deploy if avg OOS return > current
  baseline AND decay < 70%.

### Step 3 â€” Risk-parity / volatility-targeting sizer

**Why:** Today `risk_pct=0.5%` is per-trade and price-aware via ATR â€” but
position **risk contribution** to the portfolio is uneven because some coins
move 3Ã— as much as others on a given day. Risk parity equalises the
*expected* daily P&L variance across positions.

**What:**
- Per coin compute realised daily vol over a rolling window
  (e.g. 30d std of 1H returns Ã— âˆš24).
- Allocate: `target_dollar_vol_per_position = equity Ã— portfolio_vol_target /
  sqrt(N_positions)`; `size = target_dollar_vol / (price Ã— coin_vol)`.
- Honour the per-trade ATR stop as a hard cap.
- Walk-forward this sizer against the current ATR sizer.

### Step 4 â€” Hyperliquid HIP-3 multi-dex integration (xyz: oil / equities / metals)

**Why:** The `xyz` HIP-3 dex on HL exposes ~65 markets including
`xyz:CL` (oil), `xyz:BRENTOIL`, `xyz:GOLD`, `xyz:SILVER`, `xyz:SP500`.
These are uncorrelated to crypto and broaden the opportunity set.

**What:**
- Generalise `HyperliquidAPI` calls to accept a `dex` parameter so we can
  call `metaAndAssetCtxs` against `xyz`.
- Track separate margin pool for `xyz` (HIP-3 dexes have isolated equity).
- Trading-hours guard for equities / oil sessions.
- Re-run walk-forward on the new universe before deploying.
- Parked design lives at
  [docs/future-xyz-dex-oil-equities.md](future-xyz-dex-oil-equities.md).

---

## 17) Suggested reading

See [docs/hyperliquid-docs-links.md](hyperliquid-docs-links.md) for the
official Hyperliquid API and order-type references.
