"""Read-only public REST adapter for Binance USDⓈ-M Futures."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Protocol

from .models import (
    Candle,
    ContractManifest,
    ContractManifestEntry,
    FundingRate,
    INTERVAL_MS,
    Interval,
    MarkPrice,
    Ticker24h,
    decimal_value,
)

BASE_URL = "https://fapi.binance.com"


class PublicDataUnavailable(RuntimeError):
    """The configured mainnet public endpoint cannot provide this observation."""

    def __init__(self, status: int | None, code: str, path: str, *, attempts: int = 1):
        # 仅公开固定路径，不能把查询串、网络地址或上游响应写进状态文件。
        endpoint = path.partition("?")[0].partition("#")[0]
        if endpoint not in {
            "/fapi/v1/time", "/fapi/v1/exchangeInfo", "/fapi/v1/ticker/24hr",
            "/fapi/v1/ticker/bookTicker", "/fapi/v1/klines", "/fapi/v1/markPriceKlines",
            "/fapi/v1/premiumIndex", "/fapi/v1/fundingRate",
        }:
            endpoint = "unknown"
        super().__init__(f"Binance USD-M public data unavailable ({status}, {code}) for {endpoint}")
        self.status = status
        self.code = code
        self.path = endpoint
        self.attempts = attempts

    @property
    def stops_batch(self) -> bool:
        return self.status in (418, 429, 451) or self.code == "tls_error"

    def diagnostic(self) -> dict[str, str | int | None]:
        return {"code": self.code, "http_status": self.status,
                "endpoint": self.path, "attempts": self.attempts}


class PublicTransport(Protocol):
    async def get(self, path: str, params: Mapping[str, str | int] | None = None) -> Any: ...


class AiohttpPublicTransport:
    """Lazy HTTP transport. A session opens only after an explicit collector call."""

    def __init__(self, base_url: str = BASE_URL, timeout_seconds: float = 10.0, retries: int = 2):
        if base_url.rstrip("/") != BASE_URL:
            raise ValueError("only Binance USD-M public REST host is allowed")
        if timeout_seconds <= 0 or retries < 0:
            raise ValueError("timeout must be positive and retries nonnegative")
        self._timeout_seconds = timeout_seconds
        self._retries = retries
        self._session: Any | None = None

    async def __aenter__(self) -> AiohttpPublicTransport:
        await self._ensure_session()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _ensure_session(self) -> None:
        if self._session is None:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
            self._session = aiohttp.ClientSession(base_url=BASE_URL, timeout=timeout)

    async def get(self, path: str, params: Mapping[str, str | int] | None = None) -> Any:
        if not path.startswith("/fapi/v1/") or ".." in path:
            raise ValueError("public endpoint path is outside the USD-M API")
        await self._ensure_session()
        assert self._session is not None
        import aiohttp

        for attempt in range(self._retries + 1):
            attempts = attempt + 1
            delay = 0.25 * (2 ** attempt)
            try:
                async with self._session.get(path, params=params, allow_redirects=False) as response:
                    status = response.status
                    if status == 200:
                        return await response.json()
                    # 限流、封禁和区域拒绝都停止本轮，不能当作短暂断线重试。
                    code = {418: "ip_banned", 429: "rate_limited", 451: "region_unavailable"}.get(
                        status, "http_error"
                    )
                    if status not in (500, 502, 503, 504) or attempt == self._retries:
                        raise PublicDataUnavailable(status, code, path, attempts=attempts)
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            retry_delay = float(retry_after)
                        except ValueError:
                            retry_delay = -1
                        if not 0 <= retry_delay <= 3:
                            raise PublicDataUnavailable(status, code, path, attempts=attempts)
                        delay = max(delay, retry_delay)
            except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch) as exc:
                raise PublicDataUnavailable(None, "tls_error", path, attempts=attempts) from exc
            except (TimeoutError, ConnectionError, aiohttp.ClientConnectionError,
                    aiohttp.ClientPayloadError) as exc:
                if attempt == self._retries:
                    reason = "connection_failed"
                    if isinstance(exc, TimeoutError):
                        reason = "request_timeout"
                    elif isinstance(exc, aiohttp.ClientConnectorDNSError):
                        reason = "dns_error"
                    elif isinstance(exc, ConnectionResetError) or isinstance(
                        getattr(exc, "os_error", None), ConnectionResetError
                    ):
                        reason = "connection_reset"
                    elif isinstance(exc, aiohttp.ClientPayloadError):
                        reason = "incomplete_response"
                    raise PublicDataUnavailable(None, reason, path, attempts=attempts) from exc
            await asyncio.sleep(delay)
        raise AssertionError("invalid retry count")


def _timestamp(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer timestamp")
    try:
        result = int(value)  # Binance sends millisecond timestamps as JSON numbers.
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be an integer timestamp") from exc
    if result < 0 or str(value).strip() != str(result):
        raise ValueError(f"{field} must be a nonnegative integer timestamp")
    return result


def _symbol(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.upper():
        raise ValueError("symbol must be a nonempty uppercase string")
    if not all(char.isalnum() or char == "_" for char in value):
        raise ValueError("symbol contains unsupported characters")
    return value


def _parse_candle(
    symbol: str,
    interval: Interval,
    row: Sequence[object],
    *,
    now_ms: int,
    kind: str,
) -> Candle:
    if not isinstance(row, Sequence) or isinstance(row, str | bytes):
        raise ValueError(f"{kind} kline row has an invalid shape")
    # Both full REST formats put close time after volume. Legacy marks omit volume.
    compact_mark = kind == "mark" and len(row) == 6
    if not compact_mark and len(row) < 12:
        raise ValueError(f"{kind} kline row has an invalid shape")
    open_time = _timestamp(row[0], "open_time")
    close_time = _timestamp(row[5 if compact_mark else 6], "close_time")
    open_price = decimal_value(row[1], "open", positive=True)
    high = decimal_value(row[2], "high", positive=True)
    low = decimal_value(row[3], "low", positive=True)
    close = decimal_value(row[4], "close", positive=True)
    base_volume = decimal_value(row[5], "volume") if kind == "trade" else Decimal("0")
    if base_volume < 0:
        raise ValueError("base_volume cannot be negative")
    quote_volume = decimal_value(row[7], "quote_volume") if kind == "trade" else None
    if quote_volume is not None and quote_volume < 0:
        raise ValueError("quote_volume cannot be negative")
    trade_count = _timestamp(row[8], "trade_count") if kind == "trade" else None
    taker_buy_base = decimal_value(row[9], "taker_buy_base") if kind == "trade" else None
    taker_buy_quote = decimal_value(row[10], "taker_buy_quote") if kind == "trade" else None
    if high < max(open_price, close, low) or low > min(open_price, close, high):
        raise ValueError("kline row has invalid OHLC values")
    if close_time != open_time + INTERVAL_MS[interval] - 1:
        raise ValueError("kline timestamps are inconsistent with the interval")
    if (
        taker_buy_base is not None
        and (taker_buy_base < 0 or taker_buy_base > base_volume)
        or taker_buy_quote is not None
        and (taker_buy_quote < 0 or taker_buy_quote > quote_volume)
    ):
        raise ValueError("taker buy volume is inconsistent with total volume")
    return Candle(
        _symbol(symbol), interval, open_time, close_time, open_price, high, low, close,
        base_volume, quote_volume, trade_count, close_time < now_ms, kind,
        taker_buy_base, taker_buy_quote,  # type: ignore[arg-type]
    )


class BinanceUsdMSource:
    """Public USDⓈ-M market data. No credentials, order routes, or account calls exist."""

    def __init__(self, transport: PublicTransport | None = None, clock_ms=time.time_ns):
        self.transport = transport or AiohttpPublicTransport()
        self.clock_ms = clock_ms

    def _now_ms(self) -> int:
        return self.clock_ms() // 1_000_000

    async def aclose(self) -> None:
        close = getattr(self.transport, "aclose", None)
        if close is not None:
            await close()

    async def server_time(self) -> int:
        payload = await self.transport.get("/fapi/v1/time")
        return _timestamp(payload["serverTime"], "serverTime")

    async def contract_manifest(self, exchange_time_ms: int | None = None) -> ContractManifest:
        fetched_at = self._now_ms()
        if exchange_time_ms is None:
            exchange_time_ms = await self.server_time()
        payload = await self.transport.get("/fapi/v1/exchangeInfo")
        entries = tuple(_manifest_entry(row) for row in payload.get("symbols", []))
        return ContractManifest("binance_usdm", exchange_time_ms, fetched_at, entries)

    async def ticker_24h(self) -> tuple[Ticker24h, ...]:
        payload = await self.transport.get("/fapi/v1/ticker/24hr")
        fetched_at = self._now_ms()
        if not isinstance(payload, list):
            raise ValueError("24 hour ticker response must be a list")
        return tuple(
            Ticker24h(
                _symbol(row["symbol"]),
                decimal_value(row["quoteVolume"], "quoteVolume"),
                _timestamp(row["closeTime"], "closeTime") if row.get("closeTime") is not None else None,
                fetched_at,
            )
            for row in payload
        )

    async def candles(
        self, symbol: str, interval: Interval, *, limit: int = 500, mark_price: bool = False,
        now_ms: int | None = None, start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> tuple[Candle, ...]:
        symbol = _symbol(symbol)
        if interval not in INTERVAL_MS:
            raise ValueError("unsupported interval")
        if not 1 <= limit <= 1500:
            raise ValueError("kline limit must be between 1 and 1500")
        endpoint = "/fapi/v1/markPriceKlines" if mark_price else "/fapi/v1/klines"
        params: dict[str, str | int] = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time_ms is not None:
            params["startTime"] = start_time_ms
        # A request crossing a candle boundary must not fetch a later opening.
        if now_ms is not None:
            end_time_ms = now_ms if end_time_ms is None else min(end_time_ms, now_ms)
        if end_time_ms is not None:
            params["endTime"] = end_time_ms
        payload = await self.transport.get(endpoint, params)
        if not isinstance(payload, list):
            raise ValueError("kline response must be a list")
        now = self._now_ms() if now_ms is None else now_ms
        kind = "mark" if mark_price else "trade"
        return tuple(_parse_candle(symbol, interval, row, now_ms=now, kind=kind) for row in payload)

    async def mark_price(self, symbol: str) -> MarkPrice:
        symbol = _symbol(symbol)
        payload = await self.transport.get("/fapi/v1/premiumIndex", {"symbol": symbol})
        fetched_at = self._now_ms()
        return MarkPrice(
            symbol=symbol,
            mark_price=decimal_value(payload["markPrice"], "markPrice", positive=True),
            index_price=decimal_value(payload["indexPrice"], "indexPrice", positive=True)
            if payload.get("indexPrice") not in (None, "") else None,
            last_funding_rate=decimal_value(payload["lastFundingRate"], "lastFundingRate")
            if payload.get("lastFundingRate") not in (None, "") else None,
            next_funding_time_ms=_timestamp(payload["nextFundingTime"], "nextFundingTime")
            if payload.get("nextFundingTime") is not None else None,
            event_time_ms=_timestamp(payload["time"], "time"),
            fetched_at_ms=fetched_at,
        )

    async def funding_rates(
        self, symbol: str, *, limit: int = 1, start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> tuple[FundingRate, ...]:
        """Read one history page with optional inclusive millisecond bounds."""
        symbol = _symbol(symbol)
        if not 1 <= limit <= 1000:
            raise ValueError("funding history limit must be between 1 and 1000")
        params: dict[str, str | int] = {"symbol": symbol, "limit": limit}
        for field, bound in (("startTime", start_time_ms), ("endTime", end_time_ms)):
            if bound is not None:
                if type(bound) is not int or bound < 0:
                    raise ValueError(f"{field} must be a nonnegative integer timestamp")
                params[field] = bound
        if start_time_ms is not None and end_time_ms is not None and start_time_ms > end_time_ms:
            raise ValueError("funding startTime must not exceed endTime")
        payload = await self.transport.get("/fapi/v1/fundingRate", params)
        fetched_at = self._now_ms()
        if not isinstance(payload, list):
            raise ValueError("funding response must be a list")
        result = []
        for row in payload:
            if _symbol(row["symbol"]) != symbol:
                raise ValueError("funding response symbol mismatch")
            funding_time_ms = _timestamp(row["fundingTime"], "fundingTime")
            if (
                (start_time_ms is not None and funding_time_ms < start_time_ms)
                or (end_time_ms is not None and funding_time_ms > end_time_ms)
            ):
                raise ValueError("funding response outside requested time range")
            result.append(FundingRate(
                symbol=symbol,
                funding_time_ms=funding_time_ms,
                rate=decimal_value(row["fundingRate"], "fundingRate"),
                mark_price=decimal_value(row["markPrice"], "markPrice", positive=True)
                if row.get("markPrice") not in (None, "") else None,
                fetched_at_ms=fetched_at,
            ))
        return tuple(result)


def _manifest_entry(row: Mapping[str, Any]) -> ContractManifestEntry:
    filters = {item.get("filterType"): item for item in row.get("filters", [])}
    price_filter = filters.get("PRICE_FILTER", {})
    lot_filter = filters.get("LOT_SIZE", {})
    notional_filter = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
    return ContractManifestEntry(
        symbol=_symbol(row["symbol"]),
        status=str(row.get("status", "UNKNOWN")),
        contract_type=str(row.get("contractType", "UNKNOWN")),
        quote_asset=str(row.get("quoteAsset", "")),
        margin_asset=str(row.get("marginAsset", "")),
        onboard_time_ms=_timestamp(row["onboardDate"], "onboardDate")
        if row.get("onboardDate") is not None else None,
        delivery_time_ms=_timestamp(row["deliveryDate"], "deliveryDate")
        if row.get("deliveryDate") is not None else None,
        tick_size=decimal_value(price_filter["tickSize"], "tickSize", positive=True)
        if price_filter.get("tickSize") is not None else None,
        quantity_step=decimal_value(lot_filter["stepSize"], "stepSize", positive=True)
        if lot_filter.get("stepSize") is not None else None,
        min_quantity=decimal_value(lot_filter["minQty"], "minQty", positive=True)
        if lot_filter.get("minQty") is not None else None,
        min_notional=decimal_value(
            notional_filter.get("notional", notional_filter.get("minNotional")), "minNotional", positive=True
        ) if notional_filter.get("notional", notional_filter.get("minNotional")) is not None else None,
    )
