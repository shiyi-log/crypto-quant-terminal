"""Read-only Binance USD-M private account adapter.

This module intentionally exposes only signed ``GET`` routes.  It can read a
Demo account when configured with the Demo Futures base URL, but it has no
order, cancel, transfer, or leverage endpoint.  The client is disabled by
default and a disabled client rejects before invoking its transport.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from collections.abc import Callable
from typing import Any, Generic, Protocol, TypeVar
from urllib.parse import urlencode, urlsplit

import aiohttp


DEFAULT_DEMO_BASE_URL = "https://demo-fapi.binance.com"
DEFAULT_RECV_WINDOW_MS = 5_000
MAX_HISTORY_LIMIT = 1_000
HistoryItem = TypeVar("HistoryItem")


class AccountReadDisabled(RuntimeError):
    """Raised when a private account client is used without explicit enablement."""


class BinanceRequestError(RuntimeError):
    """Raised when a signed Binance request is rejected or malformed."""

    def __init__(self, message: str, *, status: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload


@dataclass(frozen=True, slots=True)
class BinanceAccountCredentials:
    """Credentials and endpoint settings for private read requests."""

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    base_url: str = DEFAULT_DEMO_BASE_URL
    recv_window_ms: int = DEFAULT_RECV_WINDOW_MS

    def __post_init__(self) -> None:
        if not self.api_key or not self.api_key.strip():
            raise ValueError("api_key must be non-empty")
        if not self.api_secret or not self.api_secret.strip():
            raise ValueError("api_secret must be non-empty")
        parsed = urlsplit(self.base_url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("base_url must use the Binance Demo HTTPS host") from exc
        if (
            self.base_url != self.base_url.strip()
            or parsed.scheme.lower() != "https"
            or parsed.hostname is None
            or parsed.hostname.lower() != "demo-fapi.binance.com"
            or port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must use the Binance Demo HTTPS host")
        if isinstance(self.recv_window_ms, bool) or self.recv_window_ms < 1:
            raise ValueError("recv_window_ms must be positive")


class BinanceTransport(Protocol):
    """Transport contract kept separate from signing and response parsing."""

    async def get(self, path: str, params: dict[str, str]) -> Any: ...


class HttpBinanceTransport:
    """Small aiohttp transport for signed private reads."""

    def __init__(
        self,
        credentials: BinanceAccountCredentials,
        *,
        timeout_seconds: float = 10.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.credentials = credentials
        self.timeout_seconds = timeout_seconds
        self._session = session
        self._owns_session = session is None

    async def __aenter__(self) -> "HttpBinanceTransport":
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()

    async def get(self, path: str, params: dict[str, str]) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        url = f"{self.credentials.base_url.rstrip('/')}{path}"
        headers = {"X-MBX-APIKEY": self.credentials.api_key}
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            async with self._session.get(
                url, params=params, headers=headers, timeout=timeout, allow_redirects=False
            ) as response:
                try:
                    payload: Any = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    raise BinanceRequestError(
                        f"Binance returned non-JSON response for {path}", status=response.status
                    ) from None
                if response.status != 200:
                    raise BinanceRequestError(
                        f"Binance private request failed for {path}", status=response.status,
                    )
                return payload
        except asyncio.TimeoutError as exc:
            raise BinanceRequestError(f"Binance request timed out for {path}") from exc
        except aiohttp.ClientError:
            raise BinanceRequestError(f"Binance request failed for {path}") from None


@dataclass(frozen=True, slots=True)
class BinancePosition:
    symbol: str
    position_amount: Decimal
    entry_price: Decimal | None
    mark_price: Decimal | None
    unrealized_pnl: Decimal
    leverage: int | None
    isolated: bool | None
    position_side: str | None = None


@dataclass(frozen=True, slots=True)
class BinanceOrder:
    symbol: str
    order_id: str
    client_order_id: str
    status: str
    side: str
    order_type: str
    orig_qty: Decimal
    executed_qty: Decimal
    avg_price: Decimal | None
    update_time_ms: int
    reduce_only: bool | None
    position_side: str | None = None
    close_position: bool | None = None
    stop_price: Decimal | None = None
    good_till_ms: int = 0


@dataclass(frozen=True, slots=True)
class BinanceFill:
    symbol: str
    trade_id: str
    order_id: str
    side: str
    price: Decimal
    quantity: Decimal
    commission: Decimal
    commission_asset: str
    realized_pnl: Decimal
    time_ms: int


@dataclass(frozen=True, slots=True)
class BinanceIncome:
    symbol: str
    income_type: str
    income: Decimal
    asset: str
    time_ms: int
    transaction_id: str | None


@dataclass(frozen=True, slots=True)
class BinanceAccountSnapshot:
    fetched_at_ms: int
    wallet_balance: Decimal
    available_balance: Decimal
    total_unrealized_pnl: Decimal
    positions: tuple[BinancePosition, ...]
    open_orders: tuple[BinanceOrder, ...]
    fills: tuple[BinanceFill, ...]
    income: tuple[BinanceIncome, ...]
    fill_symbols: tuple[str, ...]
    fills_truncated: bool
    income_truncated: bool
    # None 表示没有取得证据，空元组表示查询成功且没有记录。
    algo_orders: tuple[BinanceOrder, ...] | None = None
    risk_positions: tuple[BinancePosition, ...] | None = None
    usdt_balance: tuple[Decimal, Decimal] | None = None


@dataclass(frozen=True, slots=True)
class BinanceHistoryPage(Generic[HistoryItem]):
    """One bounded history response with an explicit truncation signal.

    Binance's endpoints return at most 1,000 rows per request. A full page may
    contain exactly 1,000 total rows or may omit older records, so callers must
    treat ``truncated=True`` as incomplete and fetch a bounded cursor window
    before using the result for reconciliation.
    """

    items: tuple[HistoryItem, ...]
    limit: int
    truncated: bool


def _validate_history_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_HISTORY_LIMIT}")


def _decimal(value: Any, field: str, *, allow_none: bool = False) -> Decimal | None:
    if value is None and allow_none:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BinanceRequestError(f"invalid Decimal field {field}") from exc
    if not result.is_finite():
        raise BinanceRequestError(f"non-finite Decimal field {field}")
    return result


def _int(
    value: Any, field: str, *, default: int | None = None, allow_none: bool = False
) -> int | None:
    if value is None and (allow_none or default is not None):
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise BinanceRequestError(f"invalid integer field {field}") from exc


def _bool(value: Any, field: str, *, allow_none: bool = False) -> bool | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise BinanceRequestError(f"invalid boolean field {field}")


def signed_query(
    params: dict[str, str], *, api_secret: str, timestamp_ms: int, recv_window_ms: int
) -> dict[str, str]:
    """Return a new signed query mapping without mutating caller parameters."""

    query = {str(key): str(value) for key, value in params.items()}
    if "signature" in query:
        raise ValueError("signature is generated by signed_query")
    query.setdefault("timestamp", str(timestamp_ms))
    query.setdefault("recvWindow", str(recv_window_ms))
    # Keep the insertion order of the returned dict identical to the exact
    # ordered query string used by Binance's signature verification.
    query = dict(sorted(query.items()))
    canonical = urlencode(list(query.items()))
    query["signature"] = hmac.new(
        api_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return query


class BinanceAccountClient:
    """Read-only private account client with explicit enablement."""

    def __init__(
        self,
        credentials: BinanceAccountCredentials,
        *,
        enabled: bool = False,
        include_checks: bool = False,
        transport: BinanceTransport | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.credentials = credentials
        self.enabled = enabled
        self.include_checks = include_checks
        self._transport = transport or HttpBinanceTransport(credentials)
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def _params(self, params: dict[str, str] | None = None) -> dict[str, str]:
        if not self.enabled:
            raise AccountReadDisabled("private account reads are disabled")
        return signed_query(
            params or {},
            api_secret=self.credentials.api_secret,
            timestamp_ms=int(self._clock_ms()),
            recv_window_ms=self.credentials.recv_window_ms,
        )

    async def close(self) -> None:
        """Close an owned HTTP session without affecting injected transports."""
        close = getattr(self._transport, "close", None)
        if close is not None:
            result = close()
            if asyncio.iscoroutine(result):
                await result

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        return await self._transport.get(path, self._params(params))

    async def account(self) -> dict[str, Any]:
        payload = await self._get("/fapi/v3/account")
        if not isinstance(payload, dict):
            raise BinanceRequestError("account response must be an object", payload=payload)
        return payload

    async def positions(self) -> tuple[BinancePosition, ...]:
        payload = await self.account()
        return await self.positions_from_payload(payload)

    async def open_orders(self, symbol: str | None = None) -> tuple[BinanceOrder, ...]:
        params = {"symbol": symbol} if symbol else None
        payload = await self._get("/fapi/v1/openOrders", params)
        return self._orders(payload)

    async def open_algo_orders(self) -> tuple[BinanceOrder, ...]:
        payload = await self._get("/fapi/v1/openAlgoOrders")
        if not isinstance(payload, list):
            raise BinanceRequestError("invalid algo orders")
        orders = []
        for item in payload:
            if not isinstance(item, dict):
                raise BinanceRequestError("invalid algo order")
            # 算法单触发后生成普通委托。只有尚未触发的 NEW 单可以计入覆盖。
            orders.append({
                **item, "orderId": item.get("algoId"), "clientOrderId": item.get("clientAlgoId"),
                "type": item.get("orderType"), "status": item.get("algoStatus"),
                "origQty": item.get("quantity"), "executedQty": "0",
                "stopPrice": item.get("triggerPrice"),
            })
        return self._orders(orders)

    async def position_risk(self) -> tuple[BinancePosition, ...]:
        raw = await self._get("/fapi/v3/positionRisk")
        return await self.positions_from_payload({"positions": raw}, risk=True)

    async def usdt_balance(self) -> tuple[Decimal, Decimal]:
        payload = await self._get("/fapi/v3/balance")
        if not isinstance(payload, list):
            raise BinanceRequestError("invalid balance")
        rows = [row for row in payload if isinstance(row, dict) and row.get("asset") == "USDT"]
        if len(rows) != 1:
            raise BinanceRequestError("invalid USDT balance")
        return (_decimal(rows[0].get("balance"), "balance"),
                _decimal(rows[0].get("availableBalance"), "availableBalance"))

    async def all_orders(
        self, symbol: str, *, limit: int = 1000
    ) -> BinanceHistoryPage[BinanceOrder]:
        _validate_history_limit(limit)
        payload = await self._get("/fapi/v1/allOrders", {"symbol": symbol, "limit": str(limit)})
        items = self._orders(payload)
        return BinanceHistoryPage(items, limit, len(items) >= limit)

    async def user_trades(
        self, symbol: str, *, limit: int = 1000
    ) -> BinanceHistoryPage[BinanceFill]:
        _validate_history_limit(limit)
        payload = await self._get("/fapi/v1/userTrades", {"symbol": symbol, "limit": str(limit)})
        if not isinstance(payload, list):
            raise BinanceRequestError("user trades response must be an array", payload=payload)
        values: list[BinanceFill] = []
        for item in payload:
            if not isinstance(item, dict):
                raise BinanceRequestError("trade item must be an object")
            required = (
                "symbol", "id", "orderId", "side", "price", "qty", "commission",
                "commissionAsset", "realizedPnl", "time",
            )
            if any(item.get(key) is None for key in required):
                raise BinanceRequestError("trade item is missing required accounting evidence")
            side = str(item["side"]).upper()
            commission = _decimal(item["commission"], "commission")
            if side not in {"BUY", "SELL"} or commission < 0 or not str(item["commissionAsset"]).strip():
                raise BinanceRequestError("trade item has invalid side or commission evidence")
            values.append(
                BinanceFill(
                    symbol=str(item["symbol"]),
                    trade_id=str(item["id"]),
                    order_id=str(item["orderId"]),
                    side=side,
                    price=_decimal(item.get("price"), "price"),
                    quantity=_decimal(item.get("qty"), "qty"),
                    commission=commission,
                    commission_asset=str(item["commissionAsset"]),
                    realized_pnl=_decimal(item["realizedPnl"], "realizedPnl"),
                    time_ms=_int(item.get("time"), "time"),
                )
            )
        items = tuple(values)
        return BinanceHistoryPage(items, limit, len(items) >= limit)

    async def income_history(
        self, *, symbol: str | None = None, income_type: str | None = None, limit: int = 1000
    ) -> BinanceHistoryPage[BinanceIncome]:
        _validate_history_limit(limit)
        params = {"limit": str(limit)}
        if symbol:
            params["symbol"] = symbol
        if income_type:
            params["incomeType"] = income_type
        payload = await self._get("/fapi/v1/income", params)
        if not isinstance(payload, list):
            raise BinanceRequestError("income response must be an array", payload=payload)
        values: list[BinanceIncome] = []
        for item in payload:
            if not isinstance(item, dict):
                raise BinanceRequestError("income item must be an object")
            if any(item.get(key) is None for key in ("incomeType", "income", "asset", "time")):
                raise BinanceRequestError("income item is missing required accounting evidence")
            if not str(item["asset"]).strip() or not str(item["incomeType"]).strip():
                raise BinanceRequestError("income item has invalid asset or type")
            values.append(
                BinanceIncome(
                    symbol=str(item.get("symbol", "")),
                    income_type=str(item.get("incomeType", "")),
                    income=_decimal(item.get("income"), "income"),
                    asset=str(item.get("asset", "")),
                    time_ms=_int(item.get("time"), "time"),
                    transaction_id=(
                        str(item["tranId"]) if item.get("tranId") is not None else None
                    ),
                )
            )
        items = tuple(values)
        return BinanceHistoryPage(items, limit, len(items) >= limit)

    async def snapshot(
        self,
        *,
        symbols: tuple[str, ...] = (),
        income_type: str | None = None,
        limit: int = 1000,
    ) -> BinanceAccountSnapshot:
        _validate_history_limit(limit)
        # 以最早采集时间判断整批新鲜度，不能用最后一笔历史查询刷新旧持仓。
        fetched_at_ms = int(self._clock_ms())
        payload = await self.account()
        raw_assets = payload.get("assets")
        if raw_assets is None:
            raise BinanceRequestError("account response is missing assets", payload=payload)
        if not isinstance(raw_assets, list):
            raise BinanceRequestError("account assets must be an array", payload=payload)
        wallet = Decimal("0")
        available = Decimal("0")
        for item in raw_assets:
            if isinstance(item, dict) and item.get("asset") == "USDT":
                wallet = _decimal(item.get("walletBalance"), "walletBalance")
                available = _decimal(item.get("availableBalance"), "availableBalance")
                break
        else:
            raise BinanceRequestError("account response is missing USDT asset", payload=payload)
        total_unrealized_pnl = _decimal(
            payload.get("totalUnrealizedProfit"), "totalUnrealizedProfit"
        )
        positions = await self.positions_from_payload(payload)
        open_orders = await self.open_orders()
        algo_orders = risk_positions = usdt_balance = None
        if self.include_checks:
            # 补充查询相互独立。失败保留未知，不能把普通订单为空当作没有止损单。
            try:
                algo_orders = await self.open_algo_orders()
            except BinanceRequestError:
                pass
            try:
                risk_positions = await self.position_risk()
            except BinanceRequestError:
                pass
            try:
                usdt_balance = await self.usdt_balance()
            except BinanceRequestError:
                pass
        trade_symbols = tuple(
            dict.fromkeys(
                (
                    *symbols,
                    *(position.symbol for position in positions if position.position_amount != 0),
                    *(order.symbol for order in open_orders),
                )
            )
        )
        fill_pages_list: list[BinanceHistoryPage[BinanceFill]] = []
        for symbol in trade_symbols:
            fill_pages_list.append(await self.user_trades(symbol, limit=limit))
        fill_pages = tuple(fill_pages_list)
        fills = tuple(fill for page in fill_pages for fill in page.items)
        income_page = await self.income_history(income_type=income_type, limit=limit)
        return BinanceAccountSnapshot(
            fetched_at_ms=fetched_at_ms,
            algo_orders=algo_orders,
            risk_positions=risk_positions,
            usdt_balance=usdt_balance,
            wallet_balance=wallet,
            available_balance=available,
            total_unrealized_pnl=total_unrealized_pnl,
            positions=positions,
            open_orders=open_orders,
            fills=fills,
            income=income_page.items,
            fill_symbols=trade_symbols,
            fills_truncated=any(page.truncated for page in fill_pages),
            income_truncated=income_page.truncated,
        )

    async def positions_from_payload(
        self, payload: dict[str, Any], *, risk: bool = False,
    ) -> tuple[BinancePosition, ...]:
        raw = payload.get("positions")
        if raw is None:
            raise BinanceRequestError("account response is missing positions", payload=payload)
        if not isinstance(raw, list):
            raise BinanceRequestError("account positions must be an array", payload=payload)
        values: list[BinancePosition] = []
        for item in raw:
            if not isinstance(item, dict):
                raise BinanceRequestError("position item must be an object")
            symbol = item.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                raise BinanceRequestError("missing position symbol")
            profit_field = "unRealizedProfit" if risk else "unrealizedProfit"
            values.append(
                BinancePosition(
                    position_side=item.get("positionSide"),
                    symbol=str(item.get("symbol", "")),
                    position_amount=_decimal(item.get("positionAmt"), "positionAmt"),
                    entry_price=_decimal(item.get("entryPrice"), "entryPrice", allow_none=not risk),
                    mark_price=_decimal(item.get("markPrice"), "markPrice", allow_none=not risk),
                    unrealized_pnl=_decimal(item.get(profit_field), profit_field),
                    leverage=_int(item.get("leverage"), "leverage", allow_none=True),
                    isolated=_bool(item.get("isolated"), "isolated", allow_none=True),
                )
            )
        return tuple(values)

    @staticmethod
    def _orders(payload: Any) -> tuple[BinanceOrder, ...]:
        if not isinstance(payload, list):
            raise BinanceRequestError("orders response must be an array", payload=payload)
        values: list[BinanceOrder] = []
        for item in payload:
            if not isinstance(item, dict):
                raise BinanceRequestError("order item must be an object")
            required = ("symbol", "orderId", "clientOrderId", "status", "side", "type", "origQty", "executedQty")
            if any(item.get(key) is None for key in required):
                raise BinanceRequestError("order item is missing required status evidence")
            if any(not str(item[field]).strip() for field in required):
                raise BinanceRequestError("empty order field")
            average = item.get("avgPrice")
            values.append(
                BinanceOrder(
                    symbol=str(item.get("symbol", "")),
                    order_id=str(item.get("orderId", "")),
                    client_order_id=str(item.get("clientOrderId", "")),
                    status=str(item.get("status", "")),
                    side=str(item.get("side", "")),
                    order_type=str(item.get("type", "")),
                    orig_qty=_decimal(item.get("origQty"), "origQty"),
                    executed_qty=_decimal(item.get("executedQty"), "executedQty"),
                    avg_price=_decimal(average, "avgPrice", allow_none=True),
                    update_time_ms=_int(item.get("updateTime", item.get("time", 0)), "updateTime"),
                    reduce_only=_bool(item.get("reduceOnly"), "reduceOnly", allow_none=True),
                    position_side=item.get("positionSide"),
                    close_position=_bool(item.get("closePosition"), "closePosition", allow_none=True),
                    stop_price=_decimal(item.get("stopPrice"), "stopPrice", allow_none=True),
                    good_till_ms=_int(item.get("goodTillDate"), "goodTillDate", default=0),
                )
            )
        return tuple(values)


__all__ = [
    "AccountReadDisabled",
    "BinanceAccountClient",
    "BinanceAccountCredentials",
    "BinanceAccountSnapshot",
    "BinanceFill",
    "BinanceHistoryPage",
    "BinanceIncome",
    "BinanceOrder",
    "BinancePosition",
    "BinanceRequestError",
    "BinanceTransport",
    "HttpBinanceTransport",
    "signed_query",
]
