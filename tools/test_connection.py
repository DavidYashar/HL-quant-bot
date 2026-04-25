"""Quick connectivity + account test for Hyperliquid."""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import requests
from config import Config
from hyperliquid_api import HyperliquidAPI

print("=== Hyperliquid Connection Test ===")
net = "MAINNET" if not Config.TESTNET else "TESTNET"
print(f"Address: {Config.ADDRESS}")
print(f"Network: {net}")
print(f"API URL: {Config.INFO_URL}")
print()

# 1. Account state
print("--- Account State ---")
resp = requests.post(Config.INFO_URL, json={"type": "clearinghouseState", "user": Config.ADDRESS}, timeout=10)
resp.raise_for_status()
state = resp.json()
ms = state.get("marginSummary", {})
acct_val = float(ms.get("accountValue", 0))
margin_used = float(ms.get("totalMarginUsed", 0))
ntl_pos = float(ms.get("totalNtlPos", 0))
raw_usd = float(ms.get("totalRawUsd", 0))
withdrawable = float(ms.get("withdrawable", 0))
print(f"  Account Value:      ${acct_val:,.2f}")
print(f"  Total Margin Used:  ${margin_used:,.2f}")
print(f"  Total Ntl Position: ${ntl_pos:,.2f}")
print(f"  Total Raw USD:      ${raw_usd:,.2f}")
print(f"  Available to Trade: ${withdrawable:,.2f}")
print()

# 2. Open positions
positions = state.get("assetPositions", [])
open_pos = [p for p in positions if float(p.get("position", {}).get("szi", 0)) != 0]
if open_pos:
    print(f"--- Open Positions ({len(open_pos)}) ---")
    for p in open_pos:
        pos = p.get("position", {})
        coin = pos.get("coin", "?")
        size = float(pos.get("szi", 0))
        entry = float(pos.get("entryPx", 0))
        liq = float(pos.get("liquidationPx", 0) or 0)
        upnl = float(pos.get("unrealizedPnl", 0))
        margin = float(pos.get("marginUsed", 0))
        lev = pos.get("leverage", {})
        lev_val = lev.get("value", "?")
        lev_type = lev.get("type", "?")
        side_str = "LONG" if size > 0 else "SHORT"
        print(f"  {coin}: {side_str} size={abs(size)} entry={entry:,.2f} "
              f"margin=${margin:,.2f} lev={lev_val}x({lev_type}) "
              f"uPnL=${upnl:+,.2f} liq={liq:,.2f}")
else:
    print("--- No Open Positions ---")
print()

# 3. Spot balances
print("--- Spot Balances ---")
resp2 = requests.post(Config.INFO_URL, json={"type": "spotClearinghouseState", "user": Config.ADDRESS}, timeout=10)
resp2.raise_for_status()
spot = resp2.json()
balances = spot.get("balances", [])
has_any = False
for b in balances:
    coin = b.get("coin", "?")
    total = float(b.get("total", 0))
    hold = float(b.get("hold", 0))
    if total > 0:
        print(f"  {coin}: {total:,.4f} (hold: {hold:,.4f})")
        has_any = True
if not has_any:
    print("  (none)")
print()

# 4. Per-coin max leverage
print("--- Leverage Config ---")
api = HyperliquidAPI()
for coin in Config.COINS:
    ml = api.get_max_leverage(coin)
    configured = Config.COIN_LEVERAGE_MAP.get(coin, "N/A")
    print(f"  {coin}: exchange max={ml}x | bot configured={configured}x")
print()

# 5. Current prices
print("--- Current Prices ---")
for coin in Config.COINS:
    px = api.get_current_price(coin)
    if px:
        print(f"  {coin}: ${px:,.2f}")
    else:
        print(f"  {coin}: N/A")
print()

# 6. Bot config summary
print("--- Bot Config ---")
print(f"  Candle Interval:  {Config.CANDLE_INTERVAL}")
print(f"  Scan Seconds:     {Config.SCAN_SECONDS}")
print(f"  Paper Trading:    {Config.PAPER_TRADING}")
print(f"  Live Trading:     {Config.LIVE_TRADING}")
print(f"  TP/SL:            {Config.TP_PERCENT}% / {Config.SL_PERCENT}%")
print(f"  Margin per Trade: {Config.PAPER_MARGIN_PER_TRADE_PCT}% (paper)")
print(f"  RSI Period:       {Config.RSI_PERIOD}")
print(f"  RSI Thresholds:   {Config.RSI_ENTRY_THRESHOLD} / {Config.RSI_SHORT_THRESHOLD}")
print(f"  Coins:            {Config.COINS}")
print()

print("=== Connection Test PASSED ===")
