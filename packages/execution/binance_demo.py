"""Fail-closed Binance USD-M Demo execution adapter.

The adapter is deliberately separate from the pure workflow.  It only sends
requests when ``enabled`` is explicitly true and credentials are supplied.
Tests and paper execution can inject a transport without opening a socket.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .workflow import (
    CancelOrder,
    DispatchResult,
    ExecutionPort,
    FillEvidence,
    ObservationStatus,
    OrderObservation,
    OrderCommand,
    SubmitLimit,
    SubmitMarket,
)

DEMO_BASE_URL = "https://demo-fapi.binance.com"
_ORDER_PATH = "/fapi/v1/order"
_USER_TRADES_PATH = "/fapi/v1/userTrades"


class DemoTransportError(RuntimeError):
    """Transport failure with the HTTP status when one was available."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DemoTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        params: dict[str, str],
        headers: dict[str, str],
    ) -> Any: ...


class UrllibDemoTransport:
    """Small synchronous transport for explicit Demo calls."""

    def __init__(self, base_url: str = DEMO_BASE_URL, timeout_seconds: float = 10.0) -> None:
        if base_url.rstrip("/") != DEMO_BASE_URL:
            raise ValueError("only Binance USD-M Demo host is allowed")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.base_url = DEMO_BASE_URL
        self.timeout_seconds = timeout_seconds

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, str],
        headers: dict[str, str],
    ) -> Any:
        if not path.startswith("/fapi/v1/") or ".." in path:
            raise ValueError("Demo endpoint path is outside the USD-M API")
        encoded = urlencode(params).encode("ascii")
        if method in {"GET", "DELETE"}:
            url = f"{self.base_url}{path}?{encoded.decode('ascii')}"
            body = None
        else:
            url = f"{self.base_url}{path}"
            body = encoded
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"code": exc.code, "msg": raw or exc.reason}
            raise DemoTransportError(str(payload), status=exc.code) from exc
        except (TimeoutError, URLError, OSError, json.JSONDecodeError) as exc:
            raise DemoTransportError(f"Demo transport failed: {exc}") from exc


@dataclass(frozen=True, slots=True)
class ProtectionOrder:
    """Parameters for a reduce-only stop or take-profit protection order."""

    client_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    stop_price: Decimal
    kind: str = "STOP_MARKET"
    close_position: bool = False
    working_type: str = "MARK_PRICE"


def _decimal_string(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError("order decimal values must be finite and positive")
    return format(value, "f")


def _order_status(value: object) -> ObservationStatus:
    mapping = {
        "NEW": ObservationStatus.OPEN,
        "PARTIALLY_FILLED": ObservationStatus.PARTIALLY_FILLED,
        "FILLED": ObservationStatus.FILLED,
        "CANCELED": ObservationStatus.CANCELLED,
        "CANCELLED": ObservationStatus.CANCELLED,
        "EXPIRED": ObservationStatus.CANCELLED,
        "REJECTED": ObservationStatus.REJECTED,
        "PENDING_CANCEL": ObservationStatus.PENDING,
    }
    return mapping.get(str(value), ObservationStatus.UNKNOWN)


class BinanceDemoExecutionPort(ExecutionPort):
    """Explicit Binance Demo order adapter implementing the workflow port.

    ``enabled=False`` is the safe default.  Repeated dispatches with the same
    client order ID return the original result without a second venue call.
    """

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        *,
        enabled: bool = False,
        permission_check: Callable[[], bool] | None = None,
        transport: DemoTransport | None = None,
        recv_window_ms: int = 5_000,
        clock_ms: Any = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        if recv_window_ms <= 0:
            raise ValueError("recv_window_ms must be positive")
        if enabled and (not api_key.strip() or not api_secret.strip()):
            raise ValueError("Demo credentials are required when execution is enabled")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.enabled = enabled
        self._permission_check = permission_check
        self.transport = transport or (UrllibDemoTransport() if enabled else None)
        self.recv_window_ms = recv_window_ms
        self.clock_ms = clock_ms
        self._dispatch_cache: dict[tuple[str, str], DispatchResult] = {}
        self._expected_prices: dict[str, Decimal] = {}

    def _can_dispatch(self) -> bool:
        return self.enabled and (self._permission_check is None or self._permission_check())

    def _signed_params(self, params: dict[str, str]) -> dict[str, str]:
        signed = dict(params)
        signed.setdefault("timestamp", str(int(self.clock_ms())))
        signed.setdefault("recvWindow", str(self.recv_window_ms))
        query = urlencode(signed)
        signed["signature"] = hmac.new(
            self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return signed

    def _request(self, method: str, path: str, params: dict[str, str]) -> Any:
        if self.transport is None:
            raise DemoTransportError("Demo execution is disabled")
        return self.transport.request(
            method,
            path,
            self._signed_params(params),
            {"X-MBX-APIKEY": self.api_key},
        )

    def _cached(self, command_type: str, client_order_id: str) -> DispatchResult | None:
        return self._dispatch_cache.get((command_type, client_order_id))

    def _store(self, command_type: str, client_order_id: str, result: DispatchResult) -> DispatchResult:
        self._dispatch_cache[(command_type, client_order_id)] = result
        return result

    def dispatch(self, command: OrderCommand) -> DispatchResult:
        client_order_id = _command_client_order_id(command)
        command_type = type(command).__name__
        cached = self._cached(command_type, client_order_id)
        if cached is not None:
            return cached
        if not self._can_dispatch():
            return self._store(
                command_type,
                client_order_id,
                DispatchResult("blocked", "demo_execution_disabled", command_type),
            )
        try:
            params = _command_params(command)
            if isinstance(command, SubmitLimit):
                self._expected_prices[command.intent.client_order_id] = command.intent.limit_price
            response = self._request(_command_method(command), _ORDER_PATH, params)
            status = "cancel_requested" if isinstance(command, CancelOrder) else "submitted"
            reason = _response_reason(response, default="venue_acknowledged")
            return self._store(command_type, client_order_id, DispatchResult(status, reason, command_type))
        except DemoTransportError as exc:
            status = "rejected" if exc.status is not None and exc.status < 500 else "unknown"
            return self._store(command_type, client_order_id, DispatchResult(status, str(exc), command_type))
        except (TypeError, ValueError, KeyError) as exc:
            return self._store(command_type, client_order_id, DispatchResult("rejected", str(exc), command_type))

    def observe_order(
        self,
        *,
        symbol: str,
        client_order_id: str,
        venue_order_id: str | None = None,
        observed_at_ms: int | None = None,
        expected_price: Decimal | None = None,
    ) -> OrderObservation:
        """Read order state and the matching trade ledger from the Demo account.

        Binance's order query does not include a ``fills`` array.  Executed
        quantities therefore require a separate ``userTrades`` read.  The
        expected price comes from the original limit intent or an explicit
        caller supplied estimate.  If either source is missing, the result is
        marked unknown so the workflow quarantines it.
        """
        params = {"symbol": symbol}
        if venue_order_id:
            params["orderId"] = venue_order_id
        else:
            params["origClientOrderId"] = client_order_id
        payload = self._request("GET", _ORDER_PATH, params)
        if not isinstance(payload, dict):
            raise DemoTransportError("Demo order response must be an object")
        status = _order_status(payload.get("status"))
        executed = Decimal(str(payload.get("executedQty", "0")))
        average_raw = payload.get("avgPrice")
        average = Decimal(str(average_raw)) if average_raw not in (None, "", "0") else None
        timestamp = int(observed_at_ms if observed_at_ms is not None else self.clock_ms())
        reason = None if status is not ObservationStatus.UNKNOWN else f"unknown_venue_status:{payload.get('status')}"
        fills: tuple[FillEvidence, ...] = ()
        if executed > 0:
            try:
                trade_params = {"symbol": symbol}
                resolved_order_id = str(payload.get("orderId") or venue_order_id or "")
                if not resolved_order_id:
                    reason = "venue_order_id_missing_for_trade_lookup"
                    status = ObservationStatus.UNKNOWN
                else:
                    trade_params["orderId"] = resolved_order_id
                    trades_payload = self._request("GET", _USER_TRADES_PATH, trade_params)
                    selected_expected = (
                        expected_price
                        if expected_price is not None
                        else self._expected_prices.get(client_order_id)
                    )
                    if not isinstance(trades_payload, list):
                        reason = "user_trades_response_invalid"
                        status = ObservationStatus.UNKNOWN
                    elif selected_expected is None:
                        reason = "expected_fill_price_unknown"
                        status = ObservationStatus.UNKNOWN
                    else:
                        _decimal_string(selected_expected)
                        fills = _parse_user_trades(
                            trades_payload,
                            symbol,
                            client_order_id,
                            resolved_order_id,
                            selected_expected,
                            timestamp,
                        )
                        if not fills or sum((fill.quantity for fill in fills), Decimal("0")) != executed:
                            fills = ()
                            reason = "user_trades_missing_or_incomplete"
                            status = ObservationStatus.UNKNOWN
            except (DemoTransportError, ArithmeticError, TypeError, ValueError, KeyError) as exc:
                fills = ()
                reason = f"user_trades_unavailable:{exc}"
                status = ObservationStatus.UNKNOWN
        return OrderObservation(
            status=status,
            observed_at_ms=timestamp,
            executed_quantity=executed,
            average_price=average,
            venue_order_id=str(payload["orderId"]) if payload.get("orderId") is not None else None,
            reason=reason,
            fills=fills,
        )

    def submit_protection(self, order: ProtectionOrder) -> DispatchResult:
        """Submit one reduce-only stop or take-profit protection order."""
        if order.kind not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            raise ValueError("protection kind must be STOP_MARKET or TAKE_PROFIT_MARKET")
        if order.side not in {"BUY", "SELL"}:
            raise ValueError("protection side must be BUY or SELL")
        if not order.client_order_id:
            raise ValueError("protection client_order_id is required")
        cached = self._cached("ProtectionOrder", order.client_order_id)
        if cached is not None:
            return cached
        if not self._can_dispatch():
            return self._store(
                "ProtectionOrder",
                order.client_order_id,
                DispatchResult("blocked", "demo_execution_disabled", "ProtectionOrder"),
            )
        params = {
            "symbol": order.symbol,
            "side": order.side,
            "type": order.kind,
            "stopPrice": _decimal_string(order.stop_price),
            "newClientOrderId": order.client_order_id,
            "workingType": order.working_type,
        }
        if order.close_position:
            params["closePosition"] = "true"
        else:
            params["quantity"] = _decimal_string(order.quantity)
            params["reduceOnly"] = "true"
        try:
            response = self._request("POST", _ORDER_PATH, params)
            return self._store(
                "ProtectionOrder",
                order.client_order_id,
                DispatchResult("submitted", _response_reason(response, default="protection_acknowledged"), "ProtectionOrder"),
            )
        except DemoTransportError as exc:
            status = "rejected" if exc.status is not None and exc.status < 500 else "unknown"
            return self._store("ProtectionOrder", order.client_order_id, DispatchResult(status, str(exc), "ProtectionOrder"))


def _command_client_order_id(command: OrderCommand) -> str:
    if isinstance(command, (SubmitLimit, SubmitMarket)):
        return command.intent.client_order_id
    return command.client_order_id


def _command_method(command: OrderCommand) -> str:
    return "DELETE" if isinstance(command, CancelOrder) else "POST"


def _command_params(command: OrderCommand) -> dict[str, str]:
    if isinstance(command, SubmitLimit):
        intent = command.intent
        params = {
            "symbol": intent.symbol,
            "side": intent.side,
            "type": "LIMIT",
            "timeInForce": "GTC",
            "quantity": _decimal_string(intent.quantity),
            "price": _decimal_string(intent.limit_price),
            "newClientOrderId": intent.client_order_id,
        }
        if intent.reduce_only:
            params["reduceOnly"] = "true"
        return params
    if isinstance(command, SubmitMarket):
        intent = command.intent
        params = {
            "symbol": intent.symbol,
            "side": intent.side,
            "type": "MARKET",
            "quantity": _decimal_string(intent.quantity),
            "newClientOrderId": intent.client_order_id,
        }
        if intent.reduce_only:
            params["reduceOnly"] = "true"
        return params
    params = {"symbol": command.symbol}
    if command.venue_order_id:
        params["orderId"] = command.venue_order_id
    else:
        params["origClientOrderId"] = command.client_order_id
    return params


def _response_reason(response: Any, *, default: str) -> str:
    if isinstance(response, dict) and response.get("msg"):
        return str(response["msg"])
    return default


def _parse_user_trades(
    raw: list[Any],
    symbol: str,
    client_order_id: str,
    order_id: str,
    expected_price: Decimal,
    timestamp: int,
) -> tuple[FillEvidence, ...]:
    fills: list[FillEvidence] = []
    for index, row in enumerate(raw):
        if not isinstance(row, dict):
            raise ValueError("user trade row must be an object")
        if row.get("symbol") is None:
            raise ValueError("user trade symbol is missing")
        if str(row["symbol"]) != symbol:
            raise ValueError("user trade symbol does not match order")
        if row.get("orderId") is None:
            raise ValueError("user trade orderId is missing")
        if str(row["orderId"]) != order_id:
            raise ValueError("user trade orderId does not match order")
        if row.get("side") not in {"BUY", "SELL"}:
            raise ValueError("user trade side must be BUY or SELL")
        quantity = Decimal(str(row.get("qty", "0")))
        if quantity <= 0:
            continue
        actual = Decimal(str(row.get("price", "0")))
        if actual <= 0:
            continue
        if "commission" not in row or row["commission"] is None:
            raise ValueError("user trade commission is missing")
        fee = Decimal(str(row["commission"]))
        if not fee.is_finite() or fee < 0:
            raise ValueError("user trade commission must be finite and non-negative")
        if "realizedPnl" not in row or row["realizedPnl"] is None:
            raise ValueError("user trade realizedPnl is missing")
        realized_pnl = Decimal(str(row["realizedPnl"]))
        fills.append(
            FillEvidence(
                fill_id=f"{client_order_id}:fill:{row.get('id', index)}",
                quantity=quantity,
                expected_price=expected_price,
                actual_price=actual,
                fee=fee,
                funding_fee=Decimal("0"),
                realized_pnl=realized_pnl,
                occurred_at_ms=int(row.get("time", timestamp)),
            )
        )
    return tuple(fills)


__all__ = [
    "BinanceDemoExecutionPort",
    "DEMO_BASE_URL",
    "DemoTransport",
    "DemoTransportError",
    "ProtectionOrder",
    "UrllibDemoTransport",
]
