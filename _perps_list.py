"""List all Hyperliquid perpetual markets with daily volume."""
import sys, requests
sys.path.insert(0, '.')
from config import Config

r = requests.post(Config.INFO_URL, json={'type': 'metaAndAssetCtxs'}, timeout=10)
data = r.json()
universe = data[0]['universe']
ctxs = data[1]

rows = []
for u, c in zip(universe, ctxs):
    name = u.get('name', '')
    max_lev = u.get('maxLeverage', 0)
    delisted = u.get('isDelisted', False)
    vol = float(c.get('dayNtlVlm', 0) or 0)
    oi_sz = float(c.get('openInterest', 0) or 0)
    mark = float(c.get('markPx', 0) or 0)
    oi_usd = oi_sz * mark
    funding = float(c.get('funding', 0) or 0)
    rows.append((name, vol, oi_usd, max_lev, mark, funding, delisted))

active = [r for r in rows if not r[6]]
delisted = [r for r in rows if r[6]]

print(f'Total perp markets: {len(rows)}')
print(f'Active: {len(active)}, Delisted: {len(delisted)}')

total_vol = sum(r[1] for r in active)
print(f'Total 24h volume (active): ${total_vol/1e9:.2f}B')
print()

active.sort(key=lambda x: -x[1])
print(f'{"#":<4}{"COIN":<10}{"24h Vol (USD)":>18}{"OI (USD)":>16}{"MaxLev":>8}{"Mark":>14}{"Fund%/h":>10}')
print('-' * 80)
for i, (n, v, oi, ml, mp, fr, _) in enumerate(active[:50], 1):
    print(f'{i:<4}{n:<10}{v:>18,.0f}{oi:>16,.0f}{ml:>8}{mp:>14,.4f}{fr*100:>10.4f}')

print()
print(f'... and {len(active)-50} more (smaller volume)')

ours = ['BTC','ETH','HYPE','SOL','XRP','AAVE','DOGE']
ours_data = [r for r in active if r[0] in ours]
print()
print('=== OUR COINS ===')
for n,v,oi,ml,mp,fr,_ in sorted(ours_data, key=lambda x: -x[1]):
    rank = next(i for i,r in enumerate(active,1) if r[0]==n)
    print(f'  #{rank:<3} {n:<6} vol=${v/1e6:>8,.1f}M  OI=${oi/1e6:>7,.1f}M  maxLev={ml}x  fund={fr*100:+.4f}%/h')
