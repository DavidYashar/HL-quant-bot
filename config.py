import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    # Wallet
    PRIVATE_KEY = (os.getenv("PRIVATE_KEY") or "").strip()
    ADDRESS = (os.getenv("ADDRESS") or "").strip().lower()

    TOP_N_COINS = int(os.getenv("TOP_N_COINS", "0"))  # 0 = manual list, >0 = auto top N
    VOLUME_SORT = os.getenv("VOLUME_SORT", "true").lower() == "true"  # true=volume, false=OI

    # Network & Mode
    TESTNET = os.getenv("TESTNET", "false").lower() == "true"
    PAPER_TRADING = os.getenv("PAPER_TRADING", "true").lower() == "true"
    MOCK_EQUITY = float(os.getenv("MOCK_EQUITY", "10000.0"))

    # Live trading switches
    # LIVE_TRADING must be true to send real orders (when PAPER_TRADING=false).
    LIVE_TRADING = os.getenv("LIVE_TRADING", "false").lower() == "true"
    # Hard guard: MUST be set to YES to allow live orders.
    HL_LIVE_CONFIRM = (os.getenv("HL_LIVE_CONFIRM", "") or "").strip().upper() == "YES"

    # If true, attempt to set max leverage before placing live orders.
    # (This is separate from LIVE_USE_MAX_LEVERAGE which controls sizing/selection logic.)
    LIVE_AUTO_SET_MAX_LEVERAGE = os.getenv("LIVE_AUTO_SET_MAX_LEVERAGE", "true").lower() == "true"

    # Logging / outputs
    # In live mode we write to a separate folder so paper logs remain untouched.
    LIVE_LOG_DIR = os.getenv("LIVE_LOG_DIR", "live_logs")

    # Paper trading capital simulation
    # We treat MOCK_EQUITY as the starting cash balance.
    # Each new paper position reserves margin from cash; closing a position releases margin + realized PnL.
    PAPER_MARGIN_PER_TRADE_PCT = float(os.getenv("PAPER_MARGIN_PER_TRADE_PCT", "30.0"))
    PAPER_MIN_MARGIN = float(os.getenv("PAPER_MIN_MARGIN", "10.0"))
    # If true, use exchange-reported per-coin max leverage (from /info metaAndAssetCtxs).
    PAPER_USE_MAX_LEVERAGE = os.getenv("PAPER_USE_MAX_LEVERAGE", "true").lower() == "true"
    # Fallback leverage if max leverage is unavailable.
    PAPER_FIXED_LEVERAGE = int(os.getenv("PAPER_FIXED_LEVERAGE", "5"))

    # Endpoints
    INFO_URL = "https://api.hyperliquid-testnet.xyz/info" if TESTNET else "https://api.hyperliquid.xyz/info"
    EXCHANGE_URL = "https://api.hyperliquid-testnet.xyz/exchange" if TESTNET else "https://api.hyperliquid.xyz/exchange"
    WS_URL = "wss://api.hyperliquid-testnet.xyz/ws" if TESTNET else "wss://api.hyperliquid.xyz/ws"

    # REST safety / rate-limit hygiene
    # All REST requests use this timeout.
    REST_TIMEOUT_SECONDS = float(os.getenv("REST_TIMEOUT_SECONDS", "2.0"))
    # l2Book price calls are cached for this long (seconds) to reduce REST pressure.
    PRICE_CACHE_TTL_SECONDS = float(os.getenv("PRICE_CACHE_TTL_SECONDS", "0.8"))
    # Minimum interval between REST l2Book calls per coin (seconds).
    REST_PRICE_MIN_INTERVAL_SECONDS = float(os.getenv("REST_PRICE_MIN_INTERVAL_SECONDS", "0.2"))
    # Prevent rapid WS restart loops if TOP_N_COINS flips frequently.
    WS_RESTART_COOLDOWN_SECONDS = float(os.getenv("WS_RESTART_COOLDOWN_SECONDS", "10.0"))

    # Trading (filter empty coins from split)
    raw_coins = [coin.strip() for coin in os.getenv("COINS", "BTC,ETH,HYPE,TON,ASTER,NEAR,LINK,TAO,ENA,XPL,xyz:CL").split(",")]
    COINS = [coin for coin in raw_coins if coin]  # Removes empty strings

    CANDLE_INTERVAL = os.getenv("CANDLE_INTERVAL", "15m")
    # If true, signals are computed using the latest *closed* candle (recommended).
    # This prevents entering based on an in-progress candle that can still change.
    ONLY_CLOSED_CANDLES = os.getenv("ONLY_CLOSED_CANDLES", "true").lower() == "true"
    # Data bootstrap & runtime loops
    BOOTSTRAP_CANDLES = int(os.getenv("BOOTSTRAP_CANDLES", "200"))
    PRICE_POLL_SECONDS = float(os.getenv("PRICE_POLL_SECONDS", "5"))
    # How often the bot refreshes top coins + re-fetches candles + logs indicator values
    SCAN_SECONDS = float(os.getenv("SCAN_SECONDS", "60"))

    # Reporting / monitoring
    # How often to print a full performance report (trades, PnL, open positions) and export JSON.
    REPORT_SECONDS = float(os.getenv("REPORT_SECONDS", "43200"))  # 12 hours

    # === Output: single JSON file (closed trades only) ===
    TRADE_HISTORY_JSON_PATH = os.getenv(
        "TRADE_HISTORY_JSON_PATH",
        os.path.join(LIVE_LOG_DIR, "trade_history.json") if not PAPER_TRADING else "logs/trade_history.json",
    )

    # Legacy paths kept for backward compatibility (set to empty/disabled).
    STATUS_JSON_PATH = ""
    TRADES_JSON_PATH = ""
    RECENT_TRADES_LIMIT = int(os.getenv("RECENT_TRADES_LIMIT", "50"))

    # Persistence / analysis
    RESUME_FROM_STATUS_JSON = os.getenv("RESUME_FROM_STATUS_JSON", "true").lower() == "true"
    FRESH_STATUS_JSON_ON_START = False

    # JSONL streams disabled.
    APPEND_TRADE_EVENTS_JSONL = False
    TRADE_EVENTS_JSONL_PATH = ""
    APPEND_STATUS_SNAPSHOTS_JSONL = False
    STATUS_SNAPSHOTS_JSONL_PATH = ""

    RISK_PERCENT = float(os.getenv("RISK_PERCENT", "1.0"))
    TP_PERCENT = float(os.getenv("TP_PERCENT", "0.667"))
    SL_PERCENT = float(os.getenv("SL_PERCENT", "0.333"))
    MAX_POSITIONS_PER_COIN = int(os.getenv("MAX_POSITIONS_PER_COIN", "1"))

    # Optional dynamic TP/SL (ATR-based)
    USE_ATR_TPSL = os.getenv("USE_ATR_TPSL", "false").lower() == "true"
    ATR_PERIOD = int(os.getenv("ATR_PERIOD", "14"))
    ATR_SL_MULT = float(os.getenv("ATR_SL_MULT", "1.5"))
    ATR_TP_MULT = float(os.getenv("ATR_TP_MULT", "3.0"))

    # Strategy — RSI only
    RSI_PERIOD = int(os.getenv("RSI_PERIOD", "14"))
    RSI_ENTRY_THRESHOLD = float(os.getenv("RSI_ENTRY_THRESHOLD", "30"))
    RSI_SHORT_THRESHOLD = float(os.getenv("RSI_SHORT_THRESHOLD", "70"))

    # Per-coin leverage (e.g. "BTC:30,ETH:25").  Falls back to LIVE_MAX_LEVERAGE_CAP.
    _raw_coin_lev = os.getenv("COIN_LEVERAGE_MAP", "BTC:30,ETH:25")
    # Helper: normalize a coin symbol — preserves builder-dex prefix (lowercase) and
    # uppercases the asset name. Default-dex coins are simply uppercased.
    @staticmethod
    def norm_coin(s: str) -> str:
        s = (str(s) if s is not None else "").strip()
        if not s:
            return ""
        if ":" in s:
            d, a = s.split(":", 1)
            return f"{d.strip().lower()}:{a.strip().upper()}"
        return s.upper()

    # Internal helper for module-level parsing below (cannot reference Config.norm_coin yet)
    def _norm_coin_local(s: str) -> str:
        s = (str(s) if s is not None else "").strip()
        if not s:
            return ""
        if ":" in s:
            d, a = s.split(":", 1)
            return f"{d.strip().lower()}:{a.strip().upper()}"
        return s.upper()

    COIN_LEVERAGE_MAP: dict[str, int] = {}
    # Accepted token forms (comma-separated):
    #   "BTC:30"           — default-dex coin
    #   "xyz:CL=20"        — builder-dex coin (use '=' to disambiguate from prefix colon)
    for _tok in _raw_coin_lev.split(","):
        _tok = _tok.strip()
        if not _tok:
            continue
        _c = _l = None
        if "=" in _tok:
            _c, _l = _tok.split("=", 1)
        elif ":" in _tok:
            _parts = _tok.split(":")
            if len(_parts) == 2:
                _c, _l = _parts[0], _parts[1]
            elif len(_parts) == 3:
                # "dex:ASSET:LEV"
                _c, _l = f"{_parts[0]}:{_parts[1]}", _parts[2]
        if _c is None or _l is None:
            continue
        try:
            COIN_LEVERAGE_MAP[_norm_coin_local(_c)] = int(str(_l).strip())
        except Exception:
            continue
    del _tok, _raw_coin_lev

    # ── Per-coin strategy overrides (HIP-3 builder dex assets often need different params) ──
    # Format:  "<coin>:<key>=<val>[,<key>=<val>...];<coin>:..."
    # Keys: th (entry_threshold), tp (tp_atr_mult), sl (sl_atr_mult), cd (cooldown_bars),
    #       risk (risk_pct), lev (leverage), min_margin (min margin USD per trade).
    # Example:
    #   COIN_STRATEGY_OVERRIDES="xyz:CL:th=50,tp=3.5,sl=1.5,cd=3,risk=3.0,lev=20,min_margin=3"
    #   (semicolon between coins)
    # Default for xyz:CL: walk-forward winner (5/7 OOS wins, +14.9% sum on $50 isolated pool).
    # min_margin=3 lets the $50 xyz pool actually trade at 3% risk × 20x lev (vs the global
    # default of $10 which is sized for the $200 default-dex pool).
    _raw_overrides = os.getenv(
        "COIN_STRATEGY_OVERRIDES",
        "xyz:CL:th=50,tp=3.5,sl=1.5,cd=3,risk=3.0,lev=20,min_margin=3",
    )
    COIN_STRATEGY_OVERRIDES: dict[str, dict[str, float]] = {}
    for _coin_block in (_raw_overrides or "").split(";"):
        _coin_block = _coin_block.strip()
        if not _coin_block:
            continue
        _eq_idx = _coin_block.find("=")
        if _eq_idx < 0:
            continue
        _last_colon = _coin_block.rfind(":", 0, _eq_idx)
        if _last_colon < 0:
            continue
        _coin_part = _coin_block[:_last_colon]
        _kv_part = _coin_block[_last_colon + 1:]
        _coin_key = _norm_coin_local(_coin_part)
        _overrides: dict[str, float] = {}
        for _kv in _kv_part.split(","):
            _kv = _kv.strip()
            if not _kv or "=" not in _kv:
                continue
            _k, _v = _kv.split("=", 1)
            try:
                _overrides[_k.strip().lower()] = float(_v.strip())
            except Exception:
                continue
        if _coin_key and _overrides:
            COIN_STRATEGY_OVERRIDES[_coin_key] = _overrides
            if "lev" in _overrides:
                COIN_LEVERAGE_MAP[_coin_key] = int(_overrides["lev"])
    del _raw_overrides
    del _norm_coin_local  # cleanup module-level helper

    # ── Per-coin pool routing (HIP-3 builder dexes use isolated USDC pools) ──
    @classmethod
    def dex_for_coin(cls, coin: str) -> str:
        s = (str(coin) if coin is not None else "").strip()
        if ":" in s:
            return s.split(":", 1)[0].strip().lower()
        return ""

    # SL cooldown: after a losing trade, block re-entry until RSI returns to neutral (30-70).
    # Time-based cooldown is kept as a hard safety floor (minutes, 0 = disabled).
    SL_COOLDOWN_MINUTES = float(os.getenv("SL_COOLDOWN_MINUTES", "0"))
    # When true, SL cooldown requires RSI to return to neutral range before re-entry.
    SL_COOLDOWN_RSI_NEUTRAL = os.getenv("SL_COOLDOWN_RSI_NEUTRAL", "true").lower() == "true"

    # === Live execution controls (used when PAPER_TRADING=false) ===
    # 30% of available-to-trade per position.
    LIVE_MARGIN_PER_TRADE_PCT = float(os.getenv("LIVE_MARGIN_PER_TRADE_PCT", "30.0")) / 100.0
    # Slippage for market entry/exit and TP/SL triggers (as a fraction, e.g. 0.01 = 1%).
    LIVE_OPEN_SLIPPAGE = float(os.getenv("LIVE_OPEN_SLIPPAGE", "0.01"))
    LIVE_TPSL_SLIPPAGE = float(os.getenv("LIVE_TPSL_SLIPPAGE", "0.01"))
    # If true, set per-coin maximum leverage before entering.
    LIVE_USE_MAX_LEVERAGE = os.getenv("LIVE_USE_MAX_LEVERAGE", "true").lower() == "true"
    # Hard cap on leverage (applied even if exchange max is higher).
    LIVE_MAX_LEVERAGE_CAP = int(os.getenv("LIVE_MAX_LEVERAGE_CAP", "30"))
    # "isolated" or "cross" (SDK uses is_cross bool)
    LIVE_LEVERAGE_TYPE = (os.getenv("LIVE_LEVERAGE_TYPE", "isolated") or "isolated").strip().lower()
    # How long to wait for TP/SL to appear in frontend_open_orders after placement.
    LIVE_TPSL_VERIFY_SECONDS = float(os.getenv("LIVE_TPSL_VERIFY_SECONDS", "6"))
    LIVE_TPSL_VERIFY_POLL_SECONDS = float(os.getenv("LIVE_TPSL_VERIFY_POLL_SECONDS", "1"))

    # If TP/SL orders are missing/not visible, attempt a repair pass (cancel+re-place) before falling back.
    LIVE_TPSL_REPAIR_ON_MISSING = os.getenv("LIVE_TPSL_REPAIR_ON_MISSING", "true").lower() == "true"
    LIVE_TPSL_REPAIR_VERIFY_SECONDS = float(os.getenv("LIVE_TPSL_REPAIR_VERIFY_SECONDS", "10"))
    LIVE_TPSL_REPAIR_COOLDOWN_SECONDS = float(os.getenv("LIVE_TPSL_REPAIR_COOLDOWN_SECONDS", "60"))

    # Dust cleanup: if a live position's remaining notional falls below this USD value,
    # the bot may attempt a reduce-only market close to sweep the remainder.
    LIVE_DUST_MAX_NOTIONAL_USD = float(os.getenv("LIVE_DUST_MAX_NOTIONAL_USD", "2.0"))

    # Used only for reporting (`can_open_new_positions`) and as a conservative threshold
    # when we can estimate withdrawable/available USD from user_state.
    LIVE_MIN_CASH_AVAILABLE = float(os.getenv("LIVE_MIN_CASH_AVAILABLE", "10.0"))
    # What to do if TP/SL placement/verification fails:
    # - "close": immediately market-close the position (safest)
    # - "watch": keep bot-side price monitoring and close when TP/SL price is reached
    LIVE_TPSL_ON_FAIL = (os.getenv("LIVE_TPSL_ON_FAIL", "close") or "close").strip().lower()
    # Skip entries when required keys are missing.
    LIVE_REQUIRE_KEYS = os.getenv("LIVE_REQUIRE_KEYS", "true").lower() == "true"