"""Trade history from Hyperliquid exchange (source of truth) since Apr 19, 2026."""
import sys
from datetime import datetime
from collections import defaultdict

sys.path.insert(0, '.')
from live_execution import LiveExecutor
from config import Config

ex = LiveExecutor(Config.ADDRESS, Config.PRIVATE_KEY, Config.TESTNET)
ex._ensure_clients()

start = int(datetime(2026, 4, 19, 0, 0).timestamp() * 1000)
end = int(datetime.now().timestamp() * 1000)

fills = ex.fetch_fills_by_time(start_time_ms=start, end_time_ms=end, aggregate_by_time=False)
fills = sorted(fills, key=lambda x: int(x.get('time', 0)))
print(f'Total fills from exchange: {len(fills)}')

closing = [f for f in fills if abs(float(f.get('closedPnl') or 0)) > 1e-9]
print(f'Closing fills (round-trips): {len(closing)}\n')

print(f'{"#":<3} {"TIME":<19} {"COIN":<5} {"SIDE":<5} {"SIZE":>10} {"PRICE":>11} {"PnL($)":>9} {"FEE":>7} {"DIR":<6}')
print('-' * 90)

total_pnl = 0.0
total_fees = 0.0
tp_count = 0
sl_count = 0
per_coin = defaultdict(lambda: {'n': 0, 'tp': 0, 'sl': 0, 'pnl': 0.0})
per_dir = defaultdict(lambda: {'n': 0, 'tp': 0, 'pnl': 0.0})

for i, f in enumerate(closing, 1):
    t = datetime.fromtimestamp(int(f.get('time', 0)) / 1000).strftime('%Y-%m-%d %H:%M:%S')
    coin = f.get('coin', '')
    side = f.get('side', '')
    sz = float(f.get('sz', 0))
    px = float(f.get('px', 0))
    pnl = float(f.get('closedPnl', 0))
    fee = float(f.get('fee', 0))
    direction = 'LONG' if side == 'A' else 'SHORT'
    total_pnl += pnl
    total_fees += fee
    if pnl > 0: tp_count += 1
    else: sl_count += 1
    per_coin[coin]['n'] += 1
    per_coin[coin]['pnl'] += pnl
    if pnl > 0: per_coin[coin]['tp'] += 1
    else: per_coin[coin]['sl'] += 1
    per_dir[direction]['n'] += 1
    per_dir[direction]['pnl'] += pnl
    if pnl > 0: per_dir[direction]['tp'] += 1
    print(f'{i:<3} {t:<19} {coin:<5} {side:<5} {sz:>10.4f} {px:>11.4f} {pnl:>+9.3f} {fee:>+7.3f} {direction:<6}')

n = len(closing)
print(f'\n=== SUMMARY ===')
print(f'Closed trades: {n}')
print(f'Wins: {tp_count} ({tp_count/max(n,1)*100:.1f}%)')
print(f'Losses: {sl_count} ({sl_count/max(n,1)*100:.1f}%)')
print(f'Realized PnL: ${total_pnl:+.2f}')
print(f'Total fees: ${total_fees:+.2f}')
print(f'Net (PnL - fees): ${total_pnl - total_fees:+.2f}')

print(f'\n=== PER COIN ===')
for coin, s in sorted(per_coin.items(), key=lambda x: -x[1]['pnl']):
    wr = s['tp'] / s['n'] * 100
    print(f'  {coin:<5} n={s["n"]:>2} TP={s["tp"]} SL={s["sl"]} WR={wr:>5.1f}% PnL=${s["pnl"]:+7.2f}')

print(f'\n=== LONG vs SHORT (closing direction) ===')
for d, s in per_dir.items():
    wr = s['tp'] / s['n'] * 100
    print(f'  {d:<6} n={s["n"]:>2} TP={s["tp"]} WR={wr:>5.1f}% PnL=${s["pnl"]:+7.2f}')

eq = ex.fetch_equity()
print(f'\n=== EQUITY ===')
print(f'Current equity: ${eq:.2f}')
print(f'Started: $200.00')
print(f'Total return: ${eq - 200:+.2f} ({(eq - 200) / 200 * 100:+.2f}%)')

opens = ex.fetch_open_positions()
print(f'\n=== OPEN POSITIONS ({len(opens)}) ===')
unr = 0.0
for p in opens:
    u = float(p.get('unrealized_pnl') or 0)
    unr += u
    print(f'  {p["coin"]:<5} {p["side"]:<5} size={p.get("size", 0):>10.4f} '
          f'entry={p.get("entry_price", 0):>10.4f} unr_pnl=${u:+.3f}')
print(f'Unrealized: ${unr:+.2f}')
