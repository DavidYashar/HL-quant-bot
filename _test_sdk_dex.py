"""Test SDK Info with builder dexes."""
from hyperliquid.info import Info
from hyperliquid.utils.constants import MAINNET_API_URL

print("Loading SDK Info with all 8 builder dexes...")
info = Info(MAINNET_API_URL, skip_ws=True, perp_dexs=["", "xyz", "flx", "vntl", "hyna", "km", "abcd", "cash", "para"])
print(f"  total coins indexed: {len(info.coin_to_asset)}")
for c in ["BTC", "ETH", "xyz:CL", "xyz:NVDA", "flx:OIL", "flx:GOLD"]:
    if c in info.coin_to_asset:
        print(f"  {c:<12} asset_id={info.coin_to_asset[c]}  sz_dec={info.asset_to_sz_decimals[info.coin_to_asset[c]]}")
    else:
        print(f"  {c:<12} NOT FOUND")
print(f"\n  name_to_asset('xyz:CL') = {info.name_to_asset('xyz:CL')}")
