from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
import math

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils.types import Cloid

from src.hl_keys import get_hl_address, get_hl_private_key
from src.network import API_URL, NETWORK
from src.market_data import resolve_coin_for_hyperliquid
from src.trade.config_live import LiveConfig
from src.trade.derivatives_hl import fetch_meta_and_ctx


def _round_size(sz: float, decimals: int) -> float:
    p = 10 ** decimals
    return int(sz * p) / p


class HyperliquidBroker:
    def __init__(self):
        pk, src = get_hl_private_key()
        print(f"HL_BROKER network={NETWORK} key_source={src}")
        self.wallet = Account.from_key(pk)
        self.info = Info(API_URL)
        self.info.timeout = 10
        self.address = self._trading_account(get_hl_address())
        self.ex = Exchange(self.wallet, base_url=API_URL,
                           account_address=self.address, timeout=10)

    def _meta_ctx_for_coin(self, coin: str) -> tuple[int, Dict[str, Any]]:
        meta_and_ctx = fetch_meta_and_ctx()
        meta = meta_and_ctx[0]
        ctxs = meta_and_ctx[1]
        universe = meta.get("universe", [])

        for i, u in enumerate(universe):
            if isinstance(u, dict) and u.get("name") == coin:
                sz_dec = int(u.get("szDecimals", 2))
                ctx = ctxs[i]
                return sz_dec, ctx

        raise RuntimeError(f"Coin not found in universe: {coin}")

    def execute_test_trade(
        self,
        cfg: LiveConfig,
        side: str = "BUY",
        notional_usd: float = 5.0,
        flatten: bool = True,
    ) -> Dict[str, Any]:
        """
        Places a tiny IOC order, and (optionally) immediately flattens with reduce-only IOC.
        """
        coin = resolve_coin_for_hyperliquid(cfg.symbol)
        sz_dec, ctx = self._meta_ctx_for_coin(coin)

        mid = float(ctx.get("midPx") or ctx.get("markPx"))
        if mid <= 0:
            raise RuntimeError("Bad midPx/markPx from ctx")

        min_notional = 10.0
        target_notional = max(float(notional_usd), min_notional)
        sz = target_notional / mid
        # round up to ensure notional >= minimum after rounding
        p = 10 ** sz_dec
        sz = math.ceil(sz * p) / p
        if sz <= 0:
            raise RuntimeError("Computed size <= 0")

        is_buy = (side.upper() == "BUY")
        # marketable limit for IOC (rounded to exchange wire format)
        if hasattr(self.ex, "_slippage_price"):
            px_open = self.ex._slippage_price(coin, is_buy, slippage=0.01, px=mid)  # type: ignore[attr-defined]
        else:
            px_open = mid * (1.001 if is_buy else 0.999)

        resp_open = self.ex.order(
            coin,
            is_buy,
            sz,
            px_open,
            {"limit": {"tif": "Ioc"}},
            reduce_only=False,
        )

        resp_close: Optional[Any] = None
        if flatten:
            if hasattr(self.ex, "_slippage_price"):
                px_close = self.ex._slippage_price(coin, (not is_buy), slippage=0.01, px=mid)  # type: ignore[attr-defined]
            else:
                px_close = mid * (0.999 if is_buy else 1.001)
            resp_close = self.ex.order(
                coin,
                (not is_buy),
                sz,
                px_close,
                {"limit": {"tif": "Ioc"}},
                reduce_only=True,
            )

        return {
            "symbol": cfg.symbol,
            "coin": coin,
            "side": side.upper(),
            "notional_usd": float(notional_usd),
            "mid_price": mid,
            "size": sz,
            "open": resp_open,
            "close": resp_close,
        }

    def _trading_account(self, configured: str) -> str:
        """The account this key really trades for. It must be the one we query."""
        role = self.info.user_role(self.wallet.address)
        if role["role"] == "agent":
            account = role["data"]["user"]
        elif role["role"] == "user":
            account = self.wallet.address
        else:
            raise SystemExit(f"STOP | signing key has unsupported role {role['role']!r}")
        if account.lower() != configured.lower():
            raise SystemExit("STOP | HL_ADDRESS is not the account this key trades for")
        return account

    # ---- reads (all raise when the answer is unknown)
    def position(self, coin: str) -> float:
        for row in self.info.user_state(self.address)["assetPositions"]:
            if row["position"]["coin"] == coin:
                return float(row["position"]["szi"])
        return 0.0

    def equity(self) -> float:
        return float(self.info.user_state(self.address)["marginSummary"]["accountValue"])

    def realized_pnl(self, since_ms: int) -> float:
        """Closed profit minus fees since then, for the whole account. Funding is not included."""
        fills = [f for f in self._fills(None, since_ms) if f["time"] >= since_ms]
        return sum(float(f["closedPnl"]) - float(f["fee"]) for f in fills)

    def mid(self, coin: str) -> float:
        book = self.info.l2_snapshot(coin)
        if abs(time.time() * 1000 - book["time"]) > 20_000:
            raise RuntimeError("stale order book or wrong system clock")
        return (float(book["levels"][0][0]["px"]) + float(book["levels"][1][0]["px"])) / 2

    @staticmethod
    def _unwrap(reply: dict) -> Optional[dict]:
        if reply["status"] == "order":
            return reply["order"]
        if reply["status"] == "unknownOid":
            return None
        raise RuntimeError(f"unexpected order status reply {reply['status']!r}")

    def order_info(self, cloid: str) -> tuple[Optional[str], Optional[dict]]:
        """(status, order), or (None, None) if the exchange does not know the id."""
        found = self._unwrap(self.info.query_order_by_cloid(self.address, Cloid.from_str(cloid)))
        return (found["status"], found["order"]) if found else (None, None)

    def trigger_orders(self, coin: str) -> list[dict]:
        """Resting trigger orders. The list has no cloid, so each is looked up."""
        result = []
        for row in self.info.frontend_open_orders(self.address):
            if row["coin"] == coin and row["isTrigger"]:
                found = self._unwrap(self.info.query_order_by_oid(self.address, row["oid"]))
                result.append({**row, "cloid": found["order"].get("cloid") if found else None})
        return result

    def _fills(self, coin: Optional[str], since_ms: int) -> list[dict]:
        """All fills since then. One reply holds at most 2000, so continue from the last time."""
        seen: Dict[int, dict] = {}
        start = since_ms
        while True:
            page = self.info.user_fills_by_time(self.address, start)
            seen.update((f["tid"], f) for f in page)
            if len(page) < 2000:
                return [f for f in seen.values() if coin in (None, f["coin"])]
            newest = max(f["time"] for f in page)
            if newest <= start:
                raise RuntimeError("fill history cannot be paged further")
            start = newest

    def outcome(self, coin: str, cloid: str, sent_ms: int, dead: bool) -> tuple[Optional[float], bool]:
        """(filled size of an IOC or None if unknown, positively refused by the exchange).
        dead: too late for the order to be accepted, and queries had time to catch up."""
        status, order = self.order_info(cloid)
        since = sent_ms - 30_000
        if order is None:
            # Unknown id alone proves nothing: also require that no fill happened since.
            return (0.0 if dead and not self._fills(coin, since) else None), False
        if status == "filled":
            return float(order["origSz"]), False
        if status == "open":
            return None, False
        size = sum(float(f["sz"]) for f in self._fills(coin, since) if f["oid"] == order["oid"])
        refused = not size and status.lower().endswith("rejected")
        return (size if size or dead or refused else None), refused

    def average_price(self, coin: str, cloid: str, sent_ms: int) -> Optional[float]:
        _, order = self.order_info(cloid)
        fills = [f for f in self._fills(coin, sent_ms - 30_000) if order and f["oid"] == order["oid"]]
        size = sum(float(f["sz"]) for f in fills)
        return sum(float(f["sz"]) * float(f["px"]) for f in fills) / size if size else None

    def tick(self, coin: str, is_buy: bool, px: float) -> float:
        """Round to a price the exchange accepts."""
        return self.ex._slippage_price(coin, is_buy, 0.0, px)

    # ---- orders. True: sent or outcome unknown. False: definitely refused.
    def size_for(self, coin: str, notional_usd: float, worst_px: float) -> float:
        """Largest size whose cost at the worst accepted price stays within notional_usd."""
        p = 10 ** self._meta_ctx_for_coin(coin)[0]
        return math.floor(notional_usd / worst_px * p) / p

    def _send(self, *args, expires_ms: int, **kwargs) -> bool:
        self.ex.set_expires_after(expires_ms)
        try:
            resp = self.ex.order(*args, **kwargs)
        except Exception as exc:
            print(f"ORDER_OUTCOME_UNKNOWN error={type(exc).__name__}", flush=True)
            return True
        print("ORDER_RESP:", resp, flush=True)
        if not isinstance(resp, dict):
            return True
        if resp.get("status") == "err":
            return False
        try:
            return "error" not in resp["response"]["data"]["statuses"][0]
        except (KeyError, IndexError, TypeError):
            return True

    def send_ioc(self, coin, is_buy, size, mid, slippage, reduce_only, cloid, expires_ms) -> bool:
        # _slippage_price also rounds to a tick the exchange accepts
        px = self.ex._slippage_price(coin, is_buy, slippage, mid)
        return self._send(coin, is_buy, size, px, {"limit": {"tif": "Ioc"}}, reduce_only=reduce_only,
                          cloid=Cloid.from_str(cloid), expires_ms=expires_ms)

    def send_stop(self, coin, is_buy, size, trigger_px, slippage, cloid, expires_ms) -> bool:
        trigger = self.tick(coin, is_buy, trigger_px)
        px = self.ex._slippage_price(coin, is_buy, slippage, trigger)
        return self._send(coin, is_buy, size, px,
                          {"trigger": {"isMarket": True, "triggerPx": trigger, "tpsl": "sl"}},
                          reduce_only=True, cloid=Cloid.from_str(cloid), expires_ms=expires_ms)

    def cancel(self, coin: str, oid: int, expires_ms: int) -> None:
        self.ex.set_expires_after(expires_ms)
        print("CANCEL_RESP:", self.ex.cancel(coin, oid), flush=True)
