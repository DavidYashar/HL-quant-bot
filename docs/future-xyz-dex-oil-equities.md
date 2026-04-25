# Future plan: Hyperliquid `xyz` builder-dex integration

> Discovered Apr 22, 2026. Park for later — do **not** build now.

## What it is

Hyperliquid supports HIP-3 builder-deployed perp dexs. The dex named **`xyz`** lists 65 markets covering oil, metals, FX, equities, and indices — categories the main HL perp universe doesn't have.

Markets we'd actually care about (ranked by 24h volume at time of discovery):

| Symbol         | Asset           | 24h Vol     | Mark     | Max Lev | Why we want it |
|----------------|-----------------|-------------|----------|---------|----------------|
| `xyz:CL`       | WTI Crude Oil   | ~$1.10 B    | $90.62   | 20×     | Inverse correlation to BTC (per user) |
| `xyz:BRENTOIL` | Brent Crude Oil | ~$326 M     | $94.25   | 20×     | Same as above, oil regime hedge |
| `xyz:SP500`    | S&P 500         | ~$309 M     | $7,099   | 50×     | Macro risk-on/off |
| `xyz:SILVER`   | Silver          | ~$260 M     | $78.04   | 25×     | Inflation / risk-off hedge |
| `xyz:GOLD`     | Gold            | ~$92 M      | $4,758   | 25×     | Risk-off hedge (PAXG on main HL fails backtest) |
| `xyz:XYZ100`   | XYZ100 index    | ~$212 M     | $26,659  | 30×     | Diversified macro index |
| `xyz:NATGAS`   | Natural Gas     | ~$7.7 M     | $2.87    | 10×     | Energy diversifier |
| `xyz:COPPER`   | Copper          | ~$5.2 M     | $6.13    | 20×     | Industrial / China proxy |

(Also FX: `xyz:EUR`, `xyz:JPY` @ 50× lev, $9–10M vol; equities: NVDA/TSLA/AAPL/MSFT/GOOGL/AMZN/META/MSTR/COIN, etc.)

## Why we're parking it

The current bot only knows the default HL perp universe. Adding `xyz` is a real engineering project:

1. **API multi-dex routing** — every `info` call (`meta`, `metaAndAssetCtxs`, `candleSnapshot`, `userState`, `clearinghouseState`, fills) needs a `dex:'xyz'` param when targeting xyz markets. Order-placement uses a different asset-id namespace per dex. Touch points:
   - `hyperliquid_api.py` (every method)
   - WebSocket subscriptions (`ws_debug.py`, live exit watcher)
2. **Symbol scheme** — code passes plain `"BTC"` everywhere. Need `coin = "xyz:CL"` form, with the api layer splitting `dex:asset` and routing accordingly. Affects:
   - `quant/engine.py` (config, decisions)
   - `quant/risk.py` (correlation pairs — likely add `BTC ↔ xyz:CL` as **inverse** pair)
   - `live_execution.py` (order placement)
   - `main.py` (loop, exit watcher)
3. **Margin pool** — xyz dex has its own isolated equity. Funds must be transferred from main perp account into the xyz sub-account on the website (or via API) before the bot can trade there. Need a startup check that warns if `xyz` equity = 0 but xyz markets are configured.
4. **Trading hours / market closures** — these are real-world assets:
   - Oil futures: Sun 6pm – Fri 5pm ET, ~1h daily maintenance break
   - Equities: 9:30am – 4pm ET, weekdays only
   - FX: 24/5
   - Metals: ~24/5
   Bot must skip entries when the underlying market is closed/illiquid (spread blows out, gap risk on re-open). Add a per-symbol `trading_hours` config.
5. **Backtest data** — verify `candleSnapshot` works with `dex:'xyz'` and that history is deep enough (90d @ 15m). Re-run per-coin filter (`_per_coin_bt.py`) over the candidates above. Only deploy survivors.
6. **Correlation model** — oil/gold/SP500 don't behave like crypto. The current correlation pairs in `quant/risk.py` need an **inverse-correlation** mode: `("BTC", "xyz:CL", inverse=True)` should block taking *same-direction* trades on opposite-correlated assets, but should allow / encourage *opposite-direction* trades.
7. **Strategy validation** — our 7-factor scorer and ATR/regime logic were tuned on crypto. Oil and equities may behave differently (lower vol, different microstructure). Consider per-asset-class param sets.

## Recommended roll-out order (when we get to it)

1. Multi-dex API adapter + symbol routing (no live trading yet — just data fetch).
2. Pull 90d of 15m candles for `xyz:CL`, `xyz:BRENTOIL`, `xyz:GOLD`, `xyz:SILVER`, `xyz:SP500`, `xyz:NATGAS`. Run per-coin backtest with current params.
3. Pick top 2–3 survivors.
4. Add trading-hours guard.
5. Add inverse-correlation pairs (BTC↔CL most importantly).
6. Manually transfer ~$50 to xyz sub-account, deploy with very small risk (0.25%).
7. Monitor for 2 weeks before scaling.

## Reference

- Dex list call: `POST /info {"type":"perpDexs"}` → returns `xyz, flx, vntl, hyna, km, abcd, cash, para`
- Markets call: `POST /info {"type":"metaAndAssetCtxs", "dex":"xyz"}`
- Web UI: <https://app.hyperliquid.xyz/trade/xyz:CL>, <https://app.hyperliquid.xyz/trade/xyz:BRENTOIL>
- Inspector script we wrote: `_xyz_inspect.py`
