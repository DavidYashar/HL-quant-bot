import os
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, cast

import requests

try:
    from urllib3.util.retry import Retry  # type: ignore
    from requests.adapters import HTTPAdapter
except Exception:  # pragma: no cover
    Retry = None  # type: ignore[assignment]
    HTTPAdapter = None  # type: ignore[assignment]

from eth_account import Account

from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils.constants import MAINNET_API_URL, TESTNET_API_URL
from hyperliquid.utils.signing import get_timestamp_ms, order_request_to_order_wire, sign_l1_action

from config import Config


def _strip_wrapping_quotes(s: str) -> str:
    s = (s or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return s


def _normalize_private_key(raw: str) -> tuple[str, str]:
    s = _strip_wrapping_quotes(raw)
    if not s:
        return "", "empty"
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", s):
        return s, "address"
    if re.fullmatch(r"0x[0-9a-fA-F]{64}", s):
        return s, "evm_privkey_0x"
    if re.fullmatch(r"[0-9a-fA-F]{64}", s):
        return "0x" + s, "evm_privkey_no0x"
    return s, "other"


def _wire8(x: float) -> float:
    return float(f"{float(x):.8f}")


def _round_sz_down(sz: float, decimals: int) -> float:
    d = max(0, int(decimals))
    m = 10**d
    return math.floor(float(sz) * m) / m


def _round_sz_up(sz: float, decimals: int) -> float:
    d = max(0, int(decimals))
    m = 10**d
    return math.ceil(float(sz) * m) / m


def _extract_order_errors(resp: dict) -> list[str]:
    try:
        if isinstance(resp, dict) and resp.get("status") == "error":
            err = resp.get("error")
            if err is not None:
                return [str(err)]
        statuses = (((resp or {}).get("response") or {}).get("data") or {}).get("statuses") or []
        out: list[str] = []
        for s in statuses:
            if isinstance(s, dict) and "error" in s:
                out.append(str(s.get("error")))
        return out
    except Exception:
        return []


@dataclass(frozen=True)
class EntryResult:
    ok: bool
    coin: str
    side: Literal["long", "short"]
    equity: float
    leverage: int
    entry_price: float
    size: float
    notional: float
    margin_est: float
    tp_price: float
    sl_price: float
    tpsl_orders_seen: int
    entry_resp: Any | None
    tpsl_resp: Any | None
    tpsl_errors: list[str]
    fallback_watch: bool


class LiveExecutor:
    def __init__(self, address: str, private_key: str, testnet: bool):
        self.address = (address or "").strip().lower()
        pk, shape = _normalize_private_key(private_key)
        self.private_key = pk
        self.private_key_shape = shape

        self.base_url = TESTNET_API_URL if bool(testnet) else MAINNET_API_URL

        self._wallet = None
        self.info: Info | None = None
        self.exchange: Exchange | None = None

        # Cache last known-good wallet info to survive transient /info anomalies.
        self._last_good_equity: float | None = None

        # Use our own REST session (with explicit timeouts) for read-only /info calls.
        # This prevents rare hangs inside the SDK's requests stack.
        self._session = requests.Session()
        if Retry is not None and HTTPAdapter is not None:
            retry = Retry(
                total=3,
                connect=3,
                read=3,
                backoff_factor=0.3,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset(["POST"]),
                raise_on_status=False,
            )
            self._session.mount("https://", HTTPAdapter(max_retries=retry))

    def _ensure_clients(self):
        if self.info is not None and self.exchange is not None:
            return
        if not self.private_key:
            raise ValueError("PRIVATE_KEY is required for live execution")
        if not self.address:
            raise ValueError("ADDRESS is required for live execution")

        self._wallet = Account.from_key(self.private_key)
        # Build the perp_dexs list from Config.COINS so the SDK indexes builder-dex assets too.
        # Default dex is always present (""); builder dex names are passed by name (e.g. "xyz", "flx").
        self._dexes_in_use = self._dexes_from_coins(list(getattr(Config, "COINS", [])))
        perp_dexs_arg: list[str] | None = self._dexes_in_use if any(d for d in self._dexes_in_use) else None
        # Info() fetches meta/spot meta; skip websocket. Pass perp_dexs so coin_to_asset includes builder dex coins.
        self.info = Info(self.base_url, skip_ws=True, perp_dexs=perp_dexs_arg)
        self.exchange = Exchange(
            self._wallet,
            base_url=self.base_url,
            account_address=self.address,
            perp_dexs=perp_dexs_arg,
        )

    @staticmethod
    def _dexes_from_coins(coins: list[str]) -> list[str]:
        """Return a list of dex names to load: [""] + sorted unique builder dexes referenced by coins."""
        out: list[str] = [""]
        seen: set[str] = set()
        for c in coins or []:
            d = Config.dex_for_coin(c)
            if d and d not in seen:
                seen.add(d)
                out.append(d)
        return out

    @staticmethod
    def _norm_coin(s: object) -> str:
        return Config.norm_coin(str(s) if s is not None else "")

    @staticmethod
    def _dex_for(coin: str) -> str:
        return Config.dex_for_coin(coin)

    def _post_info(self, payload: dict[str, Any], *, timeout_s: float | None = None) -> Any:
        timeout = float(timeout_s) if timeout_s is not None else float(getattr(Config, "REST_TIMEOUT_SECONDS", 2.0))
        resp = self._session.post(str(Config.INFO_URL), json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    def _post_info_typed(self, type_name: str, extra: dict[str, Any] | None = None, *, timeout_s: float | None = None) -> Any:
        payload: dict[str, Any] = {"type": str(type_name)}
        if extra:
            payload.update(extra)
        return self._post_info(payload, timeout_s=timeout_s)

    def get_position_size(self, coin: str) -> float:
        """Returns signed position size (szi). 0.0 means no position.

        Routes to the correct dex pool based on the coin's prefix (e.g. 'xyz:CL' → xyz pool).
        """
        coin_norm = self._norm_coin(coin)
        if not coin_norm:
            return 0.0
        dex = self._dex_for(coin_norm)
        state = self.fetch_user_state(dex=dex)
        for ap in state.get("assetPositions", []) or []:
            try:
                pos = ap.get("position") or {}
                if self._norm_coin(pos.get("coin")) != coin_norm:
                    continue
                return float(pos.get("szi", 0.0) or 0.0)
            except Exception:
                continue
        return 0.0

    def fetch_user_state(self, dex: str = "") -> dict[str, Any]:
        """Fetch raw user_state dict from Hyperliquid Info endpoint for the given dex pool.

        dex='' is the default USDC pool. dex='xyz'/'flx'/... are builder-dex pools (HIP-3).
        """
        st = self._post_info_typed(
            "clearinghouseState",
            {"user": self.address, "dex": str(dex or "")},
        )
        if not isinstance(st, dict):
            raise RuntimeError(f"user_state_not_dict: {type(st).__name__}")
        if "assetPositions" not in st:
            raise RuntimeError("user_state_missing_assetPositions")
        return st

    def fetch_user_states_all(self) -> dict[str, dict[str, Any]]:
        """Return {dex_name: user_state} for every dex referenced by Config.COINS (incl. default '')."""
        dexes = getattr(self, "_dexes_in_use", None) or self._dexes_from_coins(list(getattr(Config, "COINS", [])))
        out: dict[str, dict[str, Any]] = {}
        for d in dexes:
            try:
                out[d] = self.fetch_user_state(dex=d)
            except Exception:
                continue
        return out

    def fetch_open_positions(self) -> list[dict[str, Any]]:
        """Return a normalized list of non-zero perp positions from user_state, across ALL dex pools.

        Each element contains at least: coin, szi, side, size, entry_price, dex.
        Additional fields are best-effort depending on API response.
        """
        states = self.fetch_user_states_all()
        out: list[dict[str, Any]] = []
        for _dex, st in states.items():
            for ap in (st.get("assetPositions") or []):
                try:
                    pos = (ap or {}).get("position") or {}
                    coin = str(pos.get("coin") or "").strip()
                    if not coin:
                        continue
                    szi = float(pos.get("szi") or 0.0)
                    if abs(szi) <= 0.0:
                        continue

                    entry_px = 0.0
                    entry_px_raw = pos.get("entryPx")
                    if entry_px_raw is not None:
                        try:
                            entry_px = float(entry_px_raw)
                        except Exception:
                            entry_px = 0.0

                    leverage: int | None = None
                    leverage_raw = pos.get("leverage")
                    # clearinghouseState returns leverage as a dict: {type, value, rawUsd}
                    if isinstance(leverage_raw, dict):
                        v = leverage_raw.get("value")
                        if isinstance(v, (int, float, str)):
                            try:
                                leverage = int(float(v))
                            except Exception:
                                leverage = None
                    elif isinstance(leverage_raw, (int, float, str)) and str(leverage_raw).strip() != "":
                        try:
                            leverage = int(float(leverage_raw))
                        except Exception:
                            leverage = None

                    margin_used: float | None = None
                    margin_used_raw = pos.get("marginUsed")
                    if margin_used_raw is not None:
                        try:
                            margin_used = float(margin_used_raw)
                        except Exception:
                            margin_used = None

                    position_value: float | None = None
                    position_value_raw = pos.get("positionValue")
                    if position_value_raw is not None:
                        try:
                            position_value = float(position_value_raw)
                        except Exception:
                            position_value = None

                    unreal_pnl: float | None = None
                    unreal_pnl_raw = pos.get("unrealizedPnl")
                    if unreal_pnl_raw is not None:
                        try:
                            unreal_pnl = float(unreal_pnl_raw)
                        except Exception:
                            unreal_pnl = None

                    side = "long" if szi > 0 else "short"
                    size = abs(float(szi))
                    out.append(
                        {
                            "coin": coin,
                            "dex": str(_dex or ""),
                            "szi": float(szi),
                            "side": side,
                            "size": float(size),
                            "entry_price": float(entry_px),
                            "leverage": leverage,
                            "margin": margin_used,
                            "notional": abs(float(position_value)) if isinstance(position_value, (int, float)) else None,
                            "unrealized_pnl": unreal_pnl,
                        }
                    )
                except Exception:
                    continue
        return out

    def _fetch_position_truth(self, coin: str) -> dict[str, Any] | None:
        """Best-effort fetch of the current open position for `coin` from user_state.

        Returns a dict with keys: entry_price, size, szi, leverage, margin, notional.
        """
        try:
            target = self._norm_coin(coin)
            for p in self.fetch_open_positions():
                if self._norm_coin(p.get("coin")) != target:
                    continue
                return p
        except Exception:
            return None
        return None

    def market_close(self, coin: str, sz: float | None = None, logger=None):
        """Closes a position by market order. If sz is None, fetches current position size."""
        self._ensure_clients()
        try:
            return self._safe_market_close(coin, sz=sz, slippage=float(Config.LIVE_OPEN_SLIPPAGE))
        except Exception as e:
            if logger is not None:
                logger.warning(f"[LIVE CLOSE] failed {coin}: {e}")
            raise

    def market_close_dust(self, coin: str, *, logger=None) -> dict[str, Any]:
        """Best-effort dust sweep: close any remaining position with size rounded UP.

        Rationale: if the remaining szi is below the coin's size increment, a down-rounding
        close can leave residuals. We round up and rely on reduce-only behavior of market_close
        to avoid flipping the position.
        """
        self._ensure_clients()
        szi_abs = abs(float(self.get_position_size(coin) or 0.0))
        if szi_abs <= 0.0:
            return {"status": "skipped", "reason": "no_position"}

        try:
            sz_dec = int(self._sz_decimals(coin))
        except Exception:
            sz_dec = 0

        close_sz = _round_sz_up(float(szi_abs), int(sz_dec))
        if close_sz <= 0.0:
            return {"status": "skipped", "reason": "size_round_down_to_zero"}

        try:
            return self._safe_market_close(coin, sz=float(close_sz), slippage=float(Config.LIVE_OPEN_SLIPPAGE))
        except Exception as e:
            if logger is not None:
                logger.warning(f"[LIVE DUST CLOSE] failed {coin} sz={close_sz}: {e}")
            raise

    def preflight(self, logger) -> None:
        if Config.PAPER_TRADING:
            return

        if Config.LIVE_REQUIRE_KEYS and (not self.private_key or not self.address):
            raise ValueError("Missing ADDRESS/PRIVATE_KEY for live mode")

        if Config.LIVE_TRADING:
            if not Config.HL_LIVE_CONFIRM:
                raise ValueError("Refusing live trading: set HL_LIVE_CONFIRM=YES")

        self._ensure_clients()

        derived = (self._wallet.address or "").lower() if self._wallet else ""
        if derived and self.address and derived != self.address:
            logger.warning(f"[LIVE PREFLIGHT] ADDRESS mismatch: env={self.address} derived={derived}")

        # Connectivity / key validity (default pool).
        try:
            st = self.fetch_user_state(dex="")
        except Exception as e:
            raise RuntimeError(f"Hyperliquid user_state failed: {e}")

        # Log per-pool equity / margin usage across every dex referenced by Config.COINS.
        try:
            states = self.fetch_user_states_all()
            total_equity = 0.0
            total_margin = 0.0
            for d, st_d in states.items():
                ms = (st_d or {}).get("marginSummary") or {}
                acct = float(ms.get("accountValue") or 0.0)
                mu_raw = ms.get("totalMarginUsed")
                mu = float(mu_raw) if mu_raw is not None else 0.0
                total_equity += acct
                total_margin += mu
                label = d if d else "default"
                logger.info(f"[LIVE PREFLIGHT] pool={label:<8}  equity=${acct:.2f}  margin_used=${mu:.2f}")

            free_equity = max(0.0, total_equity - total_margin)
            eff_pct = float(Config.LIVE_MARGIN_PER_TRADE_PCT)
            lev_cap = max(1, int(getattr(Config, "LIVE_MAX_LEVERAGE_CAP", 25)))
            logger.info(
                "[LIVE PREFLIGHT] TOTAL "
                f"equity=${total_equity:.2f}  free_equity≈${free_equity:.2f}  margin_used=${total_margin:.2f} | "
                f"margin_pct={eff_pct*100:.1f}% | "
                f"use_max_lev={bool(Config.LIVE_USE_MAX_LEVERAGE)} lev_cap={lev_cap}"
            )
        except Exception as e:
            logger.warning(f"[LIVE PREFLIGHT] failed to log funds info (safe skip): {e}")

        if Config.LIVE_TRADING:
            try:
                # Signed call to validate key.
                # hyperliquid-python-sdk expects a client-supplied nonce.
                _ = self.exchange.noop(int(time.time() * 1000))  # type: ignore[union-attr]
            except Exception as e:
                raise RuntimeError(f"Hyperliquid signed noop failed: {e}")

        logger.info(
            f"[LIVE PREFLIGHT] ok base_url={self.base_url} addr={self.address} pk_shape={self.private_key_shape}"
        )

    def fetch_equity(self) -> float:
        """Total equity summed across all dex pools used by Config.COINS."""
        try:
            states = self.fetch_user_states_all()
            total = 0.0
            for st in states.values():
                ms = (st or {}).get("marginSummary") or {}
                total += float(ms.get("accountValue") or 0.0)
            if total > 0:
                self._last_good_equity = float(total)
            return float(total)
        except Exception:
            if self._last_good_equity is not None:
                return float(self._last_good_equity)
            return 0.0

    def fetch_equity_for_coin(self, coin: str) -> float:
        """Equity available in the dex pool that this coin belongs to.

        For default-dex coins → equity of the default USDC pool.
        For builder-dex coins (e.g. 'xyz:CL') → equity of that dex's isolated pool.
        """
        try:
            dex = self._dex_for(self._norm_coin(coin))
            st = self.fetch_user_state(dex=dex)
            ms = (st or {}).get("marginSummary") or {}
            return float(ms.get("accountValue") or 0.0)
        except Exception:
            return 0.0

    def fetch_funds_summary(self) -> dict[str, float | None]:
        """Return a small, stable subset of wallet funds aggregated across ALL dex pools.

        Keys:
        - equity: sum(marginSummary.accountValue) across pools
        - margin_used: sum(marginSummary.totalMarginUsed) across pools (None if none reported)
        - cash_available: sum(user_state.withdrawable) across pools (or fallback estimate)
        """
        states = self.fetch_user_states_all()
        total_equity = 0.0
        total_margin_used: float | None = None
        total_cash: float | None = None
        for st in states.values():
            ms = (st or {}).get("marginSummary") or {}
            total_equity += float(ms.get("accountValue") or 0.0)
            mu_raw = ms.get("totalMarginUsed")
            if mu_raw is not None:
                total_margin_used = (total_margin_used or 0.0) + float(mu_raw)
            wd_raw = (st or {}).get("withdrawable")
            if wd_raw is not None:
                total_cash = (total_cash or 0.0) + float(wd_raw)
        if total_cash is None and total_margin_used is not None:
            total_cash = max(0.0, float(total_equity) - float(total_margin_used))
        return {
            "equity": float(total_equity),
            "margin_used": total_margin_used,
            "cash_available": total_cash,
        }

    @staticmethod
    def _extract_first_filled(resp: Any) -> dict[str, Any] | None:
        """Best-effort extraction of the first 'filled' status from an Exchange response."""
        try:
            statuses = (((resp or {}).get("response") or {}).get("data") or {}).get("statuses") or []
            for s in statuses:
                if isinstance(s, dict) and "filled" in s and isinstance(s.get("filled"), dict):
                    return s.get("filled")
        except Exception:
            return None
        return None

    def parse_order_fill(self, resp: Any) -> dict[str, Any] | None:
        """Return {oid, avgPx, totalSz} from an order response when available."""
        filled = self._extract_first_filled(resp)
        if not filled:
            return None
        try:
            oid = filled.get("oid")
            avg_px = filled.get("avgPx")
            total_sz = filled.get("totalSz")
            out: dict[str, Any] = {}
            if oid is not None:
                out["oid"] = int(oid)
            if avg_px is not None:
                out["avgPx"] = float(avg_px)
            if total_sz is not None:
                out["totalSz"] = float(total_sz)
            return out or None
        except Exception:
            return None

    def fetch_fills_by_time(
        self, *, start_time_ms: int, end_time_ms: int, aggregate_by_time: bool = True
    ) -> list[dict[str, Any]]:
        """Fetch user fills within a time window (ms)."""
        # Use direct REST with timeout; the SDK call can occasionally block.
        fills = self._post_info_typed(
            "userFillsByTime",
            {
                "user": self.address,
                "startTime": int(start_time_ms),
                "endTime": int(end_time_ms),
                "aggregateByTime": bool(aggregate_by_time),
            },
        )
        if not fills:
            return []
        if isinstance(fills, list):
            return [f for f in fills if isinstance(f, dict)]
        return []

    def fetch_closed_pnl_for_oid(
        self, *, oid: int, start_time_ms: int, end_time_ms: int
    ) -> float | None:
        """Return Hyperliquid-reported closedPnl for a specific order id, if found."""
        try:
            fills = self.fetch_fills_by_time(
                start_time_ms=int(start_time_ms),
                end_time_ms=int(end_time_ms),
                aggregate_by_time=False,
            )
            for f in fills:
                try:
                    oid_raw = f.get("oid")
                    if oid_raw is None:
                        continue
                    if int(oid_raw) != int(oid):
                        continue
                    cp = f.get("closedPnl")
                    if cp is None:
                        continue
                    return float(cp)
                except Exception:
                    continue
        except Exception:
            return None
        return None

    def fetch_closed_pnl_for_coin(
        self, *, coin: str, start_time_ms: int, end_time_ms: int
    ) -> tuple[float | None, list[int]]:
        """Sum closedPnl for a coin over a window; useful when we don't know the exit oid."""
        coin_s = str(coin)
        total = 0.0
        found_any = False
        oids: list[int] = []
        try:
            fills = self.fetch_fills_by_time(
                start_time_ms=int(start_time_ms),
                end_time_ms=int(end_time_ms),
                aggregate_by_time=False,
            )
            for f in fills:
                try:
                    if str(f.get("coin")) != coin_s:
                        continue
                    cp = f.get("closedPnl")
                    if cp is None:
                        continue
                    cp_f = float(cp)
                    if abs(cp_f) <= 0.0:
                        continue
                    found_any = True
                    total += cp_f
                    try:
                        oid_raw = f.get("oid")
                        if oid_raw is not None:
                            oids.append(int(oid_raw))
                    except Exception:
                        pass
                except Exception:
                    continue
        except Exception:
            return (None, [])
        return (float(total) if found_any else None, oids)

    def _sz_decimals(self, coin: str) -> int:
        self._ensure_clients()
        asset = self.exchange.info.coin_to_asset[coin]  # type: ignore[union-attr]
        return int(self.exchange.info.asset_to_sz_decimals[asset])  # type: ignore[union-attr]

    def _safe_slippage_price(
        self,
        coin: str,
        is_buy: bool,
        slippage: float,
        px: float | None = None,
    ) -> float:
        """Slippage-rounded price that works for default-dex AND HIP-3 builder-dex coins.

        The SDK's `Exchange._slippage_price` has two builder-dex bugs:
          1. Calls `info.all_mids()` (default dex only) when px is not given \u2192 KeyError.
          2. Treats any asset_id >= 10_000 as spot for decimal rounding (wrong for HIP-3
             perps which start at 110_000).
        This helper is dex-aware: it fetches mids from the right dex when needed and uses
        perp rounding (6 decimals) for both default-dex perps and builder-dex perps.
        Spot assets (10_000 \u2264 asset < 110_000) still get spot rounding (8 decimals).
        """
        self._ensure_clients()
        info = self.info
        # Resolve the canonical coin key the SDK uses.
        try:
            coin_key = info.name_to_coin[coin]  # type: ignore[union-attr]
        except KeyError:
            coin_key = coin
        if px is None:
            dex = self._dex_for(self._norm_coin(coin))
            mids = info.all_mids(dex=dex)  # type: ignore[union-attr]
            if coin_key not in mids:
                raise RuntimeError(f"no mid for {coin_key} in dex={dex!r}")
            px = float(mids[coin_key])
        asset = int(info.coin_to_asset[coin_key])  # type: ignore[union-attr]
        sz_dec = int(info.asset_to_sz_decimals[asset])  # type: ignore[union-attr]
        # Spot is 10_000 \u2264 asset < 110_000. Builder-dex perps are >= 110_000 \u2192 perp rounding.
        is_spot = (10_000 <= asset < 110_000)
        px = float(px) * ((1.0 + float(slippage)) if is_buy else (1.0 - float(slippage)))
        decimals = (8 if is_spot else 6) - int(sz_dec)
        if decimals < 0:
            decimals = 0
        return round(float(f"{px:.5g}"), decimals)

    def _safe_market_open(
        self,
        coin: str,
        is_buy: bool,
        sz: float,
        px: float,
        slippage: float,
    ) -> Any:
        """Builder-dex-safe replacement for Exchange.market_open.

        Always pass `px` (we know the entry mark from the engine), so we never hit
        the broken `all_mids()` lookup. Submits as IoC limit order at the slipped price.
        """
        self._ensure_clients()
        slipped = self._safe_slippage_price(coin, is_buy, slippage, px=float(px))
        return self.exchange.order(  # type: ignore[union-attr]
            coin,
            bool(is_buy),
            float(sz),
            float(slipped),
            order_type={"limit": {"tif": "Ioc"}},
            reduce_only=False,
        )

    def _safe_market_close(
        self,
        coin: str,
        sz: float | None,
        slippage: float,
    ) -> dict[str, Any]:
        """Builder-dex-safe replacement for Exchange.market_close.

        Reads the position from the correct dex pool, fetches the right mid, and submits
        a reduce-only IoC limit order at the slipped price.
        """
        self._ensure_clients()
        coin_norm = self._norm_coin(coin)
        szi = float(self._position_szi(coin_norm))
        if abs(szi) <= 0.0:
            return {"status": "skipped", "reason": "no_position"}
        is_buy = szi < 0  # closing a short = buy; closing a long = sell
        close_sz = float(sz) if sz is not None else abs(szi)
        if close_sz <= 0:
            return {"status": "skipped", "reason": "close_sz<=0"}
        # Get current mid for this coin's dex pool.
        dex = self._dex_for(coin_norm)
        try:
            mids = self.info.all_mids(dex=dex)  # type: ignore[union-attr]
            try:
                coin_key = self.info.name_to_coin[coin]  # type: ignore[union-attr]
            except KeyError:
                coin_key = coin
            mid_px = float(mids[coin_key])
        except Exception as e:
            raise RuntimeError(f"safe_market_close: cannot fetch mid for {coin} dex={dex!r}: {e}")
        slipped = self._safe_slippage_price(coin, is_buy, slippage, px=float(mid_px))
        return self.exchange.order(  # type: ignore[union-attr]
            coin,
            bool(is_buy),
            float(close_sz),
            float(slipped),
            order_type={"limit": {"tif": "Ioc"}},
            reduce_only=True,
        )

    def _position_szi(self, coin: str) -> float:
        coin_norm = self._norm_coin(coin)
        if not coin_norm:
            return 0.0
        dex = self._dex_for(coin_norm)
        st = self.fetch_user_state(dex=dex)
        for ap in (st or {}).get("assetPositions") or []:
            pos = (ap or {}).get("position") or {}
            if self._norm_coin(pos.get("coin")) != coin_norm:
                continue
            return float(pos.get("szi") or 0.0)
        return 0.0

    def _frontend_tpsl_count(self, coin: str) -> int:
        coin_norm = self._norm_coin(coin)
        if not coin_norm:
            return 0
        # Route open-orders query to the correct dex pool.
        dex = self._dex_for(coin_norm)
        orders = self._post_info_typed(
            "frontendOpenOrders",
            {"user": self.address, "dex": str(dex or "")},
        )
        n = 0
        for o in orders or []:
            if self._norm_coin(o.get("coin")) != coin_norm:
                continue
            # Hyperliquid sometimes returns TP/SL trigger orders with isPositionTpsl=false.
            # Fall back to identifying reduce-only trigger orders by flags/orderType.
            if bool(o.get("isPositionTpsl")):
                n += 1
                continue
            if bool(o.get("reduceOnly")) and bool(o.get("isTrigger")):
                n += 1
                continue
            ot = o.get("orderType")
            if bool(o.get("reduceOnly")) and isinstance(ot, str):
                s = ot.lower()
                if ("take profit" in s) or ("stop" in s):
                    n += 1
        return n

    def _frontend_orders_for_coin(self, coin: str) -> list[dict[str, Any]]:
        coin_norm = self._norm_coin(coin)
        if not coin_norm:
            return []
        dex = self._dex_for(coin_norm)
        orders = self._post_info_typed(
            "frontendOpenOrders",
            {"user": self.address, "dex": str(dex or "")},
        )
        out: list[dict[str, Any]] = []
        for o in orders or []:
            try:
                if self._norm_coin(o.get("coin")) != coin_norm:
                    continue
                if isinstance(o, dict):
                    out.append(o)
            except Exception:
                continue
        return out

    @staticmethod
    def _is_tpsl_like_frontend_order(o: dict[str, Any]) -> bool:
        try:
            if bool(o.get("isPositionTpsl")):
                return True
            if bool(o.get("reduceOnly")) and bool(o.get("isTrigger")):
                return True
            ot = o.get("orderType")
            if bool(o.get("reduceOnly")) and isinstance(ot, str):
                s = ot.lower()
                if ("take profit" in s) or ("stop" in s):
                    return True
        except Exception:
            return False
        return False

    def _cancel_frontend_tpsl_orders(self, coin: str, *, max_cancel: int = 8, logger=None) -> int:
        """Best-effort cancel of existing TP/SL-like trigger orders for this coin.

        This is intentionally conservative (only cancel trigger+reduce-only / TP/SL-like orders).
        """
        self._ensure_clients()
        if self.exchange is None:
            return 0
        cancelled = 0
        try:
            orders = self._frontend_orders_for_coin(coin)
        except Exception as e:
            if logger:
                logger.warning(f"[TPSL REPAIR] frontendOpenOrders failed for {coin} (safe skip): {e}")
            return 0

        for o in orders:
            if cancelled >= int(max_cancel):
                break
            if not isinstance(o, dict):
                continue
            if not self._is_tpsl_like_frontend_order(o):
                continue
            oid = o.get("oid")
            if oid is None:
                continue
            try:
                _ = self.exchange.cancel(coin, int(oid))  # type: ignore[union-attr]
                cancelled += 1
            except Exception as e:
                if logger:
                    logger.warning(f"[TPSL REPAIR] cancel failed for {coin} oid={oid} (safe skip): {e}")
        return int(cancelled)

    def repair_tpsl_for_position(self, *, coin: str, tp_price: float, sl_price: float, logger) -> tuple[bool, int, list[str]]:
        """Ensure the position has 2 TP/SL trigger orders visible in frontendOpenOrders.

        Returns: (ok, seen, errors)
        """
        self._ensure_clients()
        errors: list[str] = []

        try:
            sz_dec = self._sz_decimals(coin)
        except Exception as e:
            errors.append(f"sz_decimals_failed: {e}")
            return (False, 0, errors)

        szi = 0.0
        try:
            szi = float(self._position_szi(coin))
        except Exception as e:
            errors.append(f"position_szi_failed: {e}")
            return (False, 0, errors)

        # Transient /info anomalies can briefly omit an open position.
        # Retry a few times before concluding there is no position to protect.
        if abs(float(szi)) <= 0.0:
            for _ in range(3):
                time.sleep(0.2)
                try:
                    szi = float(self._position_szi(coin))
                except Exception:
                    szi = 0.0
                if abs(float(szi)) > 0.0:
                    break

        if abs(float(szi)) <= 0.0:
            return (False, 0, ["no_open_position"])

        close_is_buy = not (szi > 0)
        close_sz = _round_sz_down(abs(float(szi)), sz_dec)
        if close_sz <= 0:
            close_sz = _round_sz_up(abs(float(szi)), sz_dec)
        if close_sz <= 0:
            return (False, 0, ["close_sz<=0"])

        try:
            tp_trigger = self._safe_slippage_price(coin, close_is_buy, 0.0, px=float(tp_price))
            sl_trigger = self._safe_slippage_price(coin, close_is_buy, 0.0, px=float(sl_price))
            tp_limit = _wire8(self._safe_slippage_price(coin, close_is_buy, float(Config.LIVE_TPSL_SLIPPAGE), px=float(tp_trigger)))
            sl_limit = _wire8(self._safe_slippage_price(coin, close_is_buy, float(Config.LIVE_TPSL_SLIPPAGE), px=float(sl_trigger)))
        except Exception as e:
            errors.append(f"trigger_rounding_failed: {e}")
            return (False, 0, errors)

        try:
            _ = self._cancel_frontend_tpsl_orders(coin, max_cancel=8, logger=logger)
        except Exception:
            pass

        tp_order = {
            "coin": coin,
            "is_buy": close_is_buy,
            "sz": _wire8(close_sz),
            "limit_px": float(tp_limit),
            "order_type": {"trigger": {"triggerPx": float(tp_trigger), "isMarket": True, "tpsl": "tp"}},
            "reduce_only": True,
        }
        sl_order = {
            "coin": coin,
            "is_buy": close_is_buy,
            "sz": _wire8(close_sz),
            "limit_px": float(sl_limit),
            "order_type": {"trigger": {"triggerPx": float(sl_trigger), "isMarket": True, "tpsl": "sl"}},
            "reduce_only": True,
        }

        try:
            _ = self._bulk_orders_grouped([tp_order, sl_order], grouping="positionTpsl")
        except Exception as e:
            errors.append(f"bulk_orders_failed: {e}")

        seen = 0
        verify_deadline = time.time() + float(getattr(Config, "LIVE_TPSL_REPAIR_VERIFY_SECONDS", 10.0))
        while time.time() < verify_deadline:
            try:
                seen = int(self._frontend_tpsl_count(coin))
                if seen >= 2:
                    break
            except Exception:
                pass
            time.sleep(max(0.2, float(getattr(Config, "LIVE_TPSL_VERIFY_POLL_SECONDS", 1.0))))

        ok = bool(seen >= 2)
        if not ok and not errors:
            errors = [f"tpsl_not_visible(seen={seen})"]
        return (bool(ok), int(seen), list(errors))

    def _bulk_orders_grouped(self, orders: list[dict[str, Any]], grouping: str) -> Any:
        """Place multiple orders with an explicit grouping.

        The installed hyperliquid-python-sdk (0.19.0) `Exchange.bulk_orders` always uses grouping="na".
        For position TP/SL brackets, we must set grouping="positionTpsl" in the signed action.
        """
        self._ensure_clients()
        if self.exchange is None:
            raise RuntimeError("exchange client not initialized")

        order_wires = [
            order_request_to_order_wire(cast(Any, order), self.exchange.info.name_to_asset(order["coin"]))
            for order in orders
        ]
        timestamp = get_timestamp_ms()
        action = {"type": "order", "orders": order_wires, "grouping": str(grouping)}
        signature = sign_l1_action(
            self.exchange.wallet,
            action,
            self.exchange.vault_address,
            timestamp,
            self.exchange.expires_after,
            self.exchange.base_url == MAINNET_API_URL,
        )
        return self.exchange._post_action(action, signature, timestamp)

    def get_frontend_tpsl_count(self, coin: str) -> int:
        """Public wrapper used by strategies for monitoring/verification."""
        return int(self._frontend_tpsl_count(coin))

    def enter_with_atr_tpsl(
        self,
        *,
        coin: str,
        side: Literal["long", "short"],
        entry_price: float,
        tp_price: float,
        sl_price: float,
        max_leverage: int | None,
        logger,
        size_override: float | None = None,
    ) -> EntryResult:
        self._ensure_clients()

        # Preserve the strategy-computed bracket distances relative to the *quote* entry.
        # After the order fills, we re-anchor TP/SL to the exchange-truth entry price.
        tp_delta = float(tp_price) - float(entry_price)
        sl_delta = float(sl_price) - float(entry_price)

        if not Config.LIVE_TRADING:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=0.0,
                leverage=int(max_leverage or 1),
                entry_price=float(entry_price),
                size=0.0,
                notional=0.0,
                margin_est=0.0,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=None,
                tpsl_resp=None,
                tpsl_errors=["LIVE_TRADING=false"],
                fallback_watch=False,
            )

        equity = self.fetch_equity()
        if equity <= 0 or entry_price <= 0:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(max_leverage or 1),
                entry_price=float(entry_price),
                size=0.0,
                notional=0.0,
                margin_est=0.0,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=None,
                tpsl_resp=None,
                tpsl_errors=[f"equity_or_price_invalid(equity={float(equity):.6f},px={float(entry_price):.6f})"],
                fallback_watch=False,
            )

        lev = max(1, int(max_leverage or 1))
        if not max_leverage:
            logger.warning(f"[LIVE] No maxLeverage for {coin}; using lev=1")
        lev_cap = max(1, int(getattr(Config, "LIVE_MAX_LEVERAGE_CAP", 25)))
        lev = min(int(lev), int(lev_cap))

        # Basic TP/SL sanity (not used for sizing, but avoids nonsense brackets).
        sl_dist = abs(float(entry_price) - float(sl_price))
        if sl_dist <= 0:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(lev),
                entry_price=float(entry_price),
                size=0.0,
                notional=0.0,
                margin_est=0.0,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=None,
                tpsl_resp=None,
                tpsl_errors=["sl_dist<=0"],
                fallback_watch=False,
            )

        # Live sizing: allocate margin as a fraction of *available* USD, then apply leverage.
        # Available USD is exchange-truth withdrawable when present; otherwise fall back to
        # free equity approximation (equity - margin_used).
        # IMPORTANT: route to the correct dex pool (HIP-3 builder dex coins use isolated USDC pools).
        coin_dex = self._dex_for(self._norm_coin(coin))
        st = self.fetch_user_state(dex=coin_dex)
        ms = (st or {}).get("marginSummary") or {}
        total_margin_used = ms.get("totalMarginUsed")
        withdrawable = (st or {}).get("withdrawable")
        # When trading a builder-dex coin, override `equity` to the per-pool account value
        # so the entry-attempt log + sizing math reflect the isolated pool, not the global sum.
        if coin_dex:
            try:
                equity = float(ms.get("accountValue") or 0.0)
            except Exception:
                pass
        cash_available: float | None = None
        if isinstance(withdrawable, (int, float, str)):
            try:
                cash_available = float(withdrawable)
            except Exception:
                cash_available = None

        free_equity = float(equity)
        margin_used_now = 0.0
        if isinstance(total_margin_used, (int, float, str)):
            try:
                margin_used_now = float(total_margin_used)
                free_equity = max(0.0, float(equity) - float(total_margin_used))
            except Exception:
                free_equity = float(equity)

        if cash_available is None:
            cash_available = float(free_equity)

        # Flat margin per trade (same as RSI bot: 20% of equity).
        eff_pct = float(Config.LIVE_MARGIN_PER_TRADE_PCT)

        if float(cash_available) < float(getattr(Config, "LIVE_MIN_CASH_AVAILABLE", 0.0)):
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(lev),
                entry_price=float(entry_price),
                size=0.0,
                notional=0.0,
                margin_est=0.0,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=None,
                tpsl_resp=None,
                tpsl_errors=["cash_available_below_min"],
                fallback_watch=False,
            )

        margin_target = float(cash_available) * float(eff_pct)

        # If the remaining margin is too small to even represent the minimum size increment
        # for this coin, fail early with a clear error instead of rounding size to zero.
        try:
            sz_dec = self._sz_decimals(coin)
            min_size = 10 ** (-int(sz_dec)) if int(sz_dec) > 0 else 1.0
            margin_needed_for_min = (float(min_size) * float(entry_price)) / float(lev)
            if float(margin_target) < float(margin_needed_for_min):
                return EntryResult(
                    ok=False,
                    coin=coin,
                    side=side,
                    equity=float(equity),
                    leverage=int(lev),
                    entry_price=float(entry_price),
                    size=0.0,
                    notional=0.0,
                    margin_est=0.0,
                    tp_price=float(tp_price),
                    sl_price=float(sl_price),
                    tpsl_orders_seen=0,
                    entry_resp=None,
                    tpsl_resp=None,
                    tpsl_errors=[
                        "insufficient_margin_for_min_size",
                        f"min_size={min_size:g}",
                        f"margin_target={float(margin_target):.6f}",
                        f"margin_needed_for_min={float(margin_needed_for_min):.6f}",
                    ],
                    fallback_watch=False,
                )
        except Exception:
            # If sizing metadata fails, proceed with best-effort rounding logic below.
            pass

        # If quant engine provides a pre-computed size, use it directly
        # instead of the flat-margin sizing below.
        sz_dec = self._sz_decimals(coin)
        if size_override is not None and float(size_override) > 0:
            size = _round_sz_down(float(size_override), sz_dec)
        else:
            notional_target = float(margin_target) * float(lev)
            size_raw = float(notional_target) / float(entry_price)
            size = _round_sz_down(size_raw, sz_dec)
        if size <= 0:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(lev),
                entry_price=float(entry_price),
                size=0.0,
                notional=0.0,
                margin_est=0.0,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=None,
                tpsl_resp=None,
                tpsl_errors=["size_round_down_to_zero"],
                fallback_watch=False,
            )

        notional = float(size) * float(entry_price)
        margin_est = float(notional) / float(lev)

        is_cross = str(Config.LIVE_LEVERAGE_TYPE) == "cross"
        if Config.LIVE_USE_MAX_LEVERAGE and max_leverage:
            try:
                lev_resp = self.exchange.update_leverage(lev, coin, is_cross=is_cross)  # type: ignore[union-attr]
                if not (isinstance(lev_resp, dict) and lev_resp.get("status") == "ok"):
                    logger.warning(f"[LEVERAGE] update_leverage not ok for {coin}: {lev_resp}")
            except Exception as e:
                logger.warning(f"[LEVERAGE] update_leverage failed for {coin}: {e}")

        is_buy_open = side == "long"
        logger.info(
            f"[LIVE ENTRY ATTEMPT] {coin} {side.upper()} equity={equity:.2f} free_equity={free_equity:.2f} "
            f"cash_available={float(cash_available):.2f} lev={lev} margin_pct={eff_pct*100:.2f}% "
            f"margin_target={margin_target:.2f} size={size:.6f} notional={notional:.2f}"
        )

        entry_resp = None
        try:
            entry_resp = self._safe_market_open(
                coin,
                is_buy_open,
                float(size),
                px=float(entry_price),
                slippage=float(Config.LIVE_OPEN_SLIPPAGE),
            )
        except Exception as e:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(lev),
                entry_price=float(entry_price),
                size=float(size),
                notional=float(notional),
                margin_est=float(margin_est),
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=entry_resp,
                tpsl_resp=None,
                tpsl_errors=[f"market_open_failed: {e}"],
                fallback_watch=False,
            )

        # Fetch actual szi (may differ slightly due to rounding/partial fills).
        szi = 0.0
        deadline = time.time() + 6.0
        while time.time() < deadline:
            szi = float(self._position_szi(coin))
            if abs(szi) > 0:
                break
            time.sleep(0.5)

        if abs(szi) <= 0:
            return EntryResult(
                ok=False,
                coin=coin,
                side=side,
                equity=float(equity),
                leverage=int(lev),
                entry_price=float(entry_price),
                size=float(size),
                notional=float(notional),
                margin_est=float(margin_est),
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tpsl_orders_seen=0,
                entry_resp=entry_resp,
                tpsl_resp=None,
                tpsl_errors=["position_not_seen_after_open"],
                fallback_watch=False,
            )

        # Exchange-truth entry price/position sizing.
        # Prefer user_state position.entryPx (canonical avg entry) over parsed fills.
        truth = self._fetch_position_truth(coin)
        fill = self.parse_order_fill(entry_resp)
        entry_px_truth = None
        size_truth = None
        notional_truth = None
        margin_truth = None
        if isinstance(truth, dict):
            entry_raw = truth.get("entry_price")
            if isinstance(entry_raw, (int, float)):
                try:
                    if float(entry_raw) > 0:
                        entry_px_truth = float(entry_raw)
                except Exception:
                    entry_px_truth = None

            size_raw2 = truth.get("size")
            if isinstance(size_raw2, (int, float)):
                try:
                    if float(size_raw2) > 0:
                        size_truth = float(size_raw2)
                except Exception:
                    size_truth = None

            notional_raw = truth.get("notional")
            if isinstance(notional_raw, (int, float)):
                try:
                    if float(notional_raw) > 0:
                        notional_truth = float(notional_raw)
                except Exception:
                    notional_truth = None

            margin_raw = truth.get("margin")
            if isinstance(margin_raw, (int, float)):
                try:
                    if float(margin_raw) > 0:
                        margin_truth = float(margin_raw)
                except Exception:
                    margin_truth = None

        if entry_px_truth is None and isinstance(fill, dict):
            avg_px_raw = fill.get("avgPx")
            if isinstance(avg_px_raw, (int, float)):
                try:
                    if float(avg_px_raw) > 0:
                        entry_px_truth = float(avg_px_raw)
                except Exception:
                    entry_px_truth = None

        entry_px_eff = float(entry_px_truth) if isinstance(entry_px_truth, (int, float)) and float(entry_px_truth) > 0 else float(entry_price)

        # Effective TP/SL anchored to the truth entry price.
        tp_price_eff = float(entry_px_eff) + float(tp_delta)
        sl_price_eff = float(entry_px_eff) + float(sl_delta)

        close_is_buy = not (szi > 0)  # to close, buy if position is short

        # Round trigger prices to valid precision.
        tp_trigger = self._safe_slippage_price(coin, close_is_buy, 0.0, px=float(tp_price_eff))
        sl_trigger = self._safe_slippage_price(coin, close_is_buy, 0.0, px=float(sl_price_eff))

        tp_limit = _wire8(self._safe_slippage_price(coin, close_is_buy, float(Config.LIVE_TPSL_SLIPPAGE), px=float(tp_trigger)))
        sl_limit = _wire8(self._safe_slippage_price(coin, close_is_buy, float(Config.LIVE_TPSL_SLIPPAGE), px=float(sl_trigger)))

        close_sz = _round_sz_down(abs(float(szi)), sz_dec)
        if close_sz <= 0:
            close_sz = _round_sz_up(abs(float(szi)), sz_dec)

        tp_order = {
            "coin": coin,
            "is_buy": close_is_buy,
            "sz": _wire8(close_sz),
            "limit_px": float(tp_limit),
            "order_type": {"trigger": {"triggerPx": float(tp_trigger), "isMarket": True, "tpsl": "tp"}},
            "reduce_only": True,
        }
        sl_order = {
            "coin": coin,
            "is_buy": close_is_buy,
            "sz": _wire8(close_sz),
            "limit_px": float(sl_limit),
            "order_type": {"trigger": {"triggerPx": float(sl_trigger), "isMarket": True, "tpsl": "sl"}},
            "reduce_only": True,
        }

        tpsl_resp = None
        try:
            # Use explicit grouping so these appear as position TP/SL orders.
            tpsl_resp = self._bulk_orders_grouped([tp_order, sl_order], grouping="positionTpsl")
        except Exception as e:
            tpsl_resp = {"status": "error", "error": str(e)}

        tpsl_errors = _extract_order_errors(tpsl_resp if isinstance(tpsl_resp, dict) else {})

        def _tpsl_resp_ack_ok(resp: Any) -> bool:
            if not isinstance(resp, dict):
                return False
            if str(resp.get("status")) != "ok":
                return False
            # Best-effort: if the API returns per-order statuses, require at least 2.
            try:
                statuses = (((resp.get("response") or {}).get("data") or {}).get("statuses"))
                if isinstance(statuses, list) and len(statuses) >= 2:
                    return True
            except Exception:
                pass
            # If status is ok and no explicit errors were extracted, still accept.
            return True

        # Verify visibility.
        seen = 0
        verify_deadline = time.time() + float(Config.LIVE_TPSL_VERIFY_SECONDS)
        while time.time() < verify_deadline:
            try:
                seen = int(self._frontend_tpsl_count(coin))
                if seen >= 2:
                    break
            except Exception:
                pass
            time.sleep(max(0.2, float(Config.LIVE_TPSL_VERIFY_POLL_SECONDS)))

        # Frontend visibility can lag or omit isPositionTpsl; however, in practice the monitor
        # relies on frontendOpenOrders visibility. When enabled, attempt a repair pass.
        ack_ok = _tpsl_resp_ack_ok(tpsl_resp)
        ok = bool(len(tpsl_errors) == 0) and (bool(seen >= 2) or bool(ack_ok))
        fallback_watch = False
        repaired_ok = False

        if (not bool(seen >= 2)) and bool(getattr(Config, "LIVE_TPSL_REPAIR_ON_MISSING", True)) and bool(ack_ok) and (len(tpsl_errors) == 0):
            try:
                rep_ok, rep_seen, rep_errs = self.repair_tpsl_for_position(
                    coin=str(coin),
                    tp_price=float(tp_price_eff),
                    sl_price=float(sl_price_eff),
                    logger=logger,
                )
                repaired_ok = bool(rep_ok)
                seen = int(rep_seen)
                if rep_errs:
                    tpsl_errors = list(tpsl_errors) + [f"repair: {x}" for x in rep_errs]
                if rep_ok:
                    ok = True
            except Exception as e:
                tpsl_errors = list(tpsl_errors) + [f"repair_failed: {e}"]

        # If brackets are still not visible, enforce the configured fallback immediately.
        # This prevents a new position from being unprotected until the monitor loop runs.
        if (not bool(seen >= 2)) and (len(tpsl_errors) == 0) and bool(ack_ok) and (not repaired_ok):
            if str(Config.LIVE_TPSL_ON_FAIL) == "watch":
                fallback_watch = True
                logger.warning(f"[TPSL UNVERIFIED] {coin}: TP/SL not visible (seen={seen}); enabling WATCH fallback")
            else:
                ok = False

        if not ok:
            logger.warning(
                f"[TPSL FAIL] {coin} seen={seen} errors={tpsl_errors} on_fail={Config.LIVE_TPSL_ON_FAIL}"
            )
            if str(Config.LIVE_TPSL_ON_FAIL) == "watch":
                fallback_watch = True
            else:
                try:
                    _ = self._safe_market_close(coin, sz=float(close_sz), slippage=float(Config.LIVE_OPEN_SLIPPAGE))
                    logger.warning(f"[TPSL FAIL] Closed position immediately for {coin}")
                except Exception as e:
                    # If we cannot close, we MUST track and enforce bot-side TP/SL.
                    fallback_watch = True
                    tpsl_errors = list(tpsl_errors) + [f"market_close_failed: {e}"]
                    logger.warning(f"[TPSL FAIL] market_close failed for {coin}; switching to WATCH: {e}")

        # If we managed to get truth notional/margin, prefer those; otherwise fall back to estimates.
        notional_eff = float(notional_truth) if isinstance(notional_truth, (int, float)) and float(notional_truth) > 0 else float(close_sz) * float(entry_px_eff)
        margin_eff = float(margin_truth) if isinstance(margin_truth, (int, float)) and float(margin_truth) > 0 else (float(notional_eff) / float(lev))

        return EntryResult(
            ok=bool(ok or fallback_watch),
            coin=coin,
            side=side,
            equity=float(equity),
            leverage=int(lev),
            entry_price=float(entry_px_eff),
            size=float(close_sz),
            notional=float(notional_eff),
            margin_est=float(margin_eff),
            tp_price=float(tp_price_eff),
            sl_price=float(sl_price_eff),
            tpsl_orders_seen=int(seen),
            entry_resp=entry_resp,
            tpsl_resp=tpsl_resp,
            tpsl_errors=list(tpsl_errors),
            fallback_watch=bool(fallback_watch),
        )
