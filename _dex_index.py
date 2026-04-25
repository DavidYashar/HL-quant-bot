"""Find perp_dex_index for flx and compute asset_id for flx:OIL."""
import requests
from config import Config

r = requests.post(Config.INFO_URL, json={"type": "perpDexs"}, timeout=15).json()
for i, d in enumerate(r):
    if d is None:
        print(f"index {i}: (default perp dex)")
    else:
        print(f"index {i}: name={d.get('name')!r}  fullName={d.get('fullName')!r}")

flx_idx = next((i for i, d in enumerate(r) if d and d.get("name") == "flx"), None)
print()
print(f"flx perp_dex_index = {flx_idx}")

# fetch flx universe
flx_meta = requests.post(Config.INFO_URL, json={"type": "metaAndAssetCtxs", "dex": "flx"}, timeout=15).json()
universe = flx_meta[0]["universe"]
oil_idx = next((i for i, u in enumerate(universe) if u["name"] == "OIL"), None)
print(f"flx:OIL index_in_meta = {oil_idx}")

if flx_idx is not None and oil_idx is not None:
    asset_id = 100000 + flx_idx * 10000 + oil_idx
    print(f"\nflx:OIL asset_id = 100000 + {flx_idx}*10000 + {oil_idx} = {asset_id}")
