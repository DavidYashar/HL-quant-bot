"""Quick wallet check — derive address from private key and query Hyperliquid."""
from eth_account import Account
from config import Config
import requests

# Derive public address from private key
acct = Account.from_key(Config.PRIVATE_KEY)
derived_addr = acct.address.lower()
config_addr = Config.ADDRESS.lower()

print(f"Derived address:  {derived_addr}")
print(f"Config ADDRESS:   {config_addr}")
print(f"Match: {derived_addr == config_addr}")

# Check Hyperliquid account state
url = "https://api.hyperliquid.xyz/info"
resp = requests.post(url, json={"type": "clearinghouseState", "user": derived_addr})
data = resp.json()

margin = data.get("marginSummary", {})
equity = float(margin.get("accountValue", 0))
withdrawable = float(margin.get("totalRawUsd", 0))
positions = data.get("assetPositions", [])
open_pos = [p for p in positions if float(p.get("position", {}).get("szi", 0)) != 0]

print(f"\n--- Hyperliquid Account ---")
print(f"Account Value: ${equity:.2f}")
print(f"Withdrawable:  ${withdrawable:.2f}")
print(f"Open positions: {len(open_pos)}")
for p in open_pos:
    pos = p["position"]
    side = "LONG" if float(pos["szi"]) > 0 else "SHORT"
    print(f"  {pos['coin']} {side} size={pos['szi']} entry={pos['entryPx']}")

if equity > 0:
    print(f"\nWallet is CONNECTED and active on Hyperliquid mainnet.")
else:
    print(f"\nWallet found but equity is $0. May need a deposit or vault connection.")
