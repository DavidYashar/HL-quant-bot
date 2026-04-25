"""Check HL spot universe for an OIL token + see if it's tradeable / has a chart."""
from __future__ import annotations
import sys, time, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import requests
import pandas as pd
from config import Config


def post(payload, timeout=15.0):
    r = requests.post(Config.INFO_URL, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


def main():
    print("="*90)
    print("  Hyperliquid SPOT universe scan for OIL / USDH-quoted tokens")
    print("="*90)

    # spotMeta returns {tokens: [...], universe: [...]}
    meta = post({"type": "spotMeta"})
    tokens = meta.get("tokens", [])
    pairs = meta.get("universe", [])
    print(f"\nspot tokens: {len(tokens)}   spot pairs: {len(pairs)}")

    # tokens have shape: {name, szDecimals, weiDecimals, index, tokenId, ...}
    # Look for anything oil/commodity-flavored
    needles = ("OIL", "WTI", "BRENT", "GOLD", "SILVER", "XAU", "USDH")
    print("\n--- Tokens with oil/commodity/USDH names ---")
    print(f"  {'idx':>4}  {'name':<14}{'szDec':>6}{'weiDec':>8}")
    matched_tokens = []
    for t in tokens:
        nm = (t.get("name") or "").upper()
        if any(n in nm for n in needles):
            matched_tokens.append(t)
            print(f"  {t.get('index'):>4}  {t.get('name'):<14}{t.get('szDecimals'):>6}{t.get('weiDecimals'):>8}")

    # Pairs have shape: {name: '@123' or 'PURR/USDC', tokens: [base_idx, quote_idx], index, isCanonical}
    # Find pairs whose base or quote is one of the matched tokens
    idx_to_name = {t["index"]: t["name"] for t in tokens}
    print("\n--- Pairs involving those tokens ---")
    print(f"  {'pair_name':<14}{'pair_idx':>10}  {'base':<10}/  {'quote':<10}{'canonical':>12}")
    matched_pairs = []
    for p in pairs:
        toks = p.get("tokens") or []
        if len(toks) != 2:
            continue
        base = idx_to_name.get(toks[0], f"#{toks[0]}")
        quote = idx_to_name.get(toks[1], f"#{toks[1]}")
        full = f"{base}/{quote}"
        if any(n in full.upper() for n in needles):
            matched_pairs.append((p, base, quote))
            print(f"  {p.get('name'):<14}{p.get('index'):>10}  {base:<10}/  {quote:<10}{str(p.get('isCanonical')):>12}")

    if not matched_pairs:
        print("  (no matching spot pairs)")
        return

    # For each matching pair, pull a sample candle batch and the latest mid
    # Spot candles use coin = pair name (the '@N' form or 'BASE/QUOTE')
    print("\n--- Spot candles + recent activity ---")
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - 30 * 24 * 60 * 60 * 1000   # 30d
    for p, base, quote in matched_pairs:
        # try both the '@N' name and 'BASE/QUOTE' name
        for coin_str in [p.get("name"), f"{base}/{quote}"]:
            if not coin_str:
                continue
            try:
                data = post({"type": "candleSnapshot",
                             "req": {"coin": coin_str, "interval": "1h",
                                     "startTime": start_ms, "endTime": end_ms}}, timeout=15)
            except Exception as e:
                print(f"    {coin_str:<14}: error {e}")
                continue
            if isinstance(data, list) and data:
                first, last = data[0], data[-1]
                print(f"    {coin_str:<14}: {len(data)} bars over 30d  "
                      f"first_close={float(first['c']):.4f}  last_close={float(last['c']):.4f}  "
                      f"30d_vol_quote={sum(float(c.get('v',0))*float(c.get('c',0)) for c in data):,.0f}")
                break
            else:
                print(f"    {coin_str:<14}: no candles returned")

    # Also fetch spotClearinghouseState concept? Not needed yet — just confirming the asset.
    print("\n" + "="*90)
    print("  If an OIL/USDH pair shows real candle activity above, it IS tradeable from")
    print("  your main USDC/USDH balance with NO sub-account transfer.")
    print("  But: it's a SPOT token (no leverage, no shorts) — you can only go long.")
    print("="*90)


if __name__ == "__main__":
    main()
