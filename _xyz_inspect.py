import requests
ctx = requests.post('https://api.hyperliquid.xyz/info', json={'type':'metaAndAssetCtxs','dex':'xyz'}).json()
print('xyz markets (' + str(len(ctx[0]['universe'])) + '):')
for u, c in zip(ctx[0]['universe'], ctx[1]):
    print(f"  {u['name']:15s} maxLev={u.get('maxLeverage'):3d}  vol24h=${float(c.get('dayNtlVlm',0)):>14,.0f}  mark=${float(c.get('markPx',0))}  oi={float(c.get('openInterest',0)):>12.2f}")
