from decimal import Decimal

from packages.execution import CancelOrder, FallbackIntent, OrderIntent, SubmitLimit, SubmitMarket
from packages.execution.binance_demo import BinanceDemoExecutionPort, ProtectionOrder


class FakeTransport:
    def __init__(self, response=None, responses=None):
        self.calls = []
        self.response = response if response is not None else {"orderId": 99, "status": "NEW"}
        self.responses = responses or {}

    def request(self, method, path, params, headers):
        self.calls.append((method, path, params, headers))
        response = self.responses.get(path, self.response)
        return response(params) if callable(response) else response


def limit_command():
    return SubmitLimit(
        OrderIntent(
            client_order_id="demo-limit-1",
            symbol="BTCUSDT",
            side="BUY",
            quantity=Decimal("0.01"),
            quantity_step=Decimal("0.01"),
            limit_price=Decimal("50000"),
            created_at_ms=1,
            timeout_at_ms=2,
        )
    )


def test_disabled_adapter_is_fail_closed_without_transport_call():
    transport = FakeTransport()
    port = BinanceDemoExecutionPort(transport=transport)

    result = port.dispatch(limit_command())

    assert result.status == "blocked"
    assert result.reason == "demo_execution_disabled"
    assert transport.calls == []


def test_limit_submission_is_signed_and_idempotent():
    transport = FakeTransport()
    port = BinanceDemoExecutionPort(
        "key", "secret", enabled=True, transport=transport, clock_ms=lambda: 1234
    )

    first = port.dispatch(limit_command())
    second = port.dispatch(limit_command())

    assert first.status == "submitted"
    assert second == first
    assert len(transport.calls) == 1
    method, path, params, headers = transport.calls[0]
    assert method == "POST" and path == "/fapi/v1/order"
    assert params["timestamp"] == "1234"
    assert len(params["signature"]) == 64
    assert params["newClientOrderId"] == "demo-limit-1"
    assert headers == {"X-MBX-APIKEY": "key"}


def test_cancel_prefers_venue_order_id_and_market_fallback_is_supported():
    transport = FakeTransport()
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    cancel = CancelOrder("demo-limit-1", "991", "BTCUSDT", 10)
    result = port.dispatch(cancel)
    assert result.status == "cancel_requested"
    assert transport.calls[0][0] == "DELETE"
    assert transport.calls[0][2]["orderId"] == "991"

    # Cancellation is a separate idempotent operation from the prior submit.
    assert len(transport.calls) == 1

    market = SubmitMarket(
        FallbackIntent(
            client_order_id="demo-limit-1:m25",
            parent_order_id="demo-limit-1",
            symbol="BTCUSDT",
            side="BUY",
            quantity=Decimal("0.01"),
            reduce_only=False,
            created_at_ms=10,
        )
    )
    assert port.dispatch(market).status == "submitted"
    assert transport.calls[-1][2]["type"] == "MARKET"


def test_observe_order_reads_user_trades_and_preserves_expected_price():
    transport = FakeTransport(responses={
        "/fapi/v1/order": {
            "orderId": 7,
            "status": "PARTIALLY_FILLED",
            "executedQty": "0.01",
            "avgPrice": "50001",
        },
        "/fapi/v1/userTrades": [{
            "id": 3,
            "symbol": "BTCUSDT",
            "orderId": 7,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "commission": "0.02",
            "realizedPnl": "0.15",
            "time": 12,
        }],
    })
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    port.dispatch(limit_command())
    observation = port.observe_order(symbol="BTCUSDT", client_order_id="demo-limit-1", venue_order_id="7")
    assert observation.status.value == "partially_filled"
    assert observation.executed_quantity == Decimal("0.01")
    assert observation.fills[0].fee == Decimal("0.02")
    assert observation.fills[0].realized_pnl == Decimal("0.15")
    assert observation.fills[0].expected_price == Decimal("50000")
    assert observation.fills[0].actual_price == Decimal("50001")
    assert [(call[0], call[1]) for call in transport.calls[-2:]] == [
        ("GET", "/fapi/v1/order"),
        ("GET", "/fapi/v1/userTrades"),
    ]
    assert transport.calls[-1][2]["orderId"] == "7"

    transport.responses["/fapi/v1/order"] = {
        "orderId": 7, "status": "MYSTERY", "executedQty": "0"
    }
    unknown = port.observe_order(symbol="BTCUSDT", client_order_id="demo-limit-1", venue_order_id="7")
    assert unknown.status.value == "unknown"
    assert "MYSTERY" in (unknown.reason or "")


def test_missing_or_incomplete_user_trades_quarantines_fill_as_unknown():
    transport = FakeTransport(responses={
        "/fapi/v1/order": {
            "orderId": 8,
            "status": "PARTIALLY_FILLED",
            "executedQty": "0.02",
            "avgPrice": "50001",
        },
        "/fapi/v1/userTrades": [{
            "id": 5,
            "symbol": "BTCUSDT",
            "orderId": 8,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "commission": "0.01",
            "realizedPnl": "0.03",
        }],
    })
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    port.dispatch(limit_command())
    observation = port.observe_order(symbol="BTCUSDT", client_order_id="demo-limit-1", venue_order_id="8")
    assert observation.status.value == "unknown"
    assert observation.fills == ()
    assert observation.reason == "user_trades_missing_or_incomplete"


def test_missing_realized_pnl_makes_trade_evidence_unknown():
    transport = FakeTransport(responses={
        "/fapi/v1/order": {
            "orderId": 10,
            "status": "PARTIALLY_FILLED",
            "executedQty": "0.01",
            "avgPrice": "50001",
        },
        "/fapi/v1/userTrades": [{
            "id": 7,
            "symbol": "BTCUSDT",
            "orderId": 10,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "commission": "0.01",
            "time": 15,
        }],
    })
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    port.dispatch(limit_command())

    result = port.observe_order(
        symbol="BTCUSDT",
        client_order_id="demo-limit-1",
        venue_order_id="10",
    )

    assert result.status.value == "unknown"
    assert result.executed_quantity == Decimal("0.01")
    assert result.fills == ()
    assert "realizedPnl is missing" in (result.reason or "")


def test_missing_commission_makes_trade_evidence_unknown():
    transport = FakeTransport(responses={
        "/fapi/v1/order": {
            "orderId": 11,
            "status": "PARTIALLY_FILLED",
            "executedQty": "0.01",
            "avgPrice": "50001",
        },
        "/fapi/v1/userTrades": [{
            "id": 8,
            "symbol": "BTCUSDT",
            "orderId": 11,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "realizedPnl": "0.03",
            "time": 16,
        }],
    })
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)

    result = port.observe_order(
        symbol="BTCUSDT",
        client_order_id="demo-limit-1",
        venue_order_id="11",
        expected_price=Decimal("50000"),
    )

    assert result.status.value == "unknown"
    assert result.executed_quantity == Decimal("0.01")
    assert result.fills == ()
    assert "commission is missing" in (result.reason or "")


def test_missing_expected_price_is_unknown_instead_of_copying_actual_price():
    transport = FakeTransport(responses={
        "/fapi/v1/order": {
            "orderId": 9,
            "status": "FILLED",
            "executedQty": "0.01",
            "avgPrice": "50001",
        },
        "/fapi/v1/userTrades": [{
            "id": 6,
            "symbol": "BTCUSDT",
            "orderId": 9,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "commission": "0.01",
        }],
    })
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    observation = port.observe_order(symbol="BTCUSDT", client_order_id="market-id", venue_order_id="9")
    assert observation.status.value == "unknown"
    assert observation.fills == ()
    assert observation.reason == "expected_fill_price_unknown"


def test_mismatched_trade_fields_quarantine_fill_evidence():
    base_order = {
        "orderId": 12,
        "status": "FILLED",
        "executedQty": "0.01",
        "avgPrice": "50001",
    }
    for key, value, reason in (
        ("symbol", "ETHUSDT", "symbol does not match"),
        ("orderId", None, "orderId is missing"),
        ("side", "HOLD", "side must be BUY or SELL"),
        ("commission", "-0.01", "commission must be finite and non-negative"),
    ):
        trade = {
            "id": 12,
            "symbol": "BTCUSDT",
            "orderId": 12,
            "side": "BUY",
            "qty": "0.01",
            "price": "50001",
            "commission": "0.01",
            "realizedPnl": "0.03",
        }
        trade[key] = value
        transport = FakeTransport(
            responses={
                "/fapi/v1/order": base_order,
                "/fapi/v1/userTrades": [trade],
            }
        )
        port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
        result = port.observe_order(
            symbol="BTCUSDT",
            client_order_id="demo-limit-1",
            venue_order_id="12",
            expected_price=Decimal("50000"),
        )
        assert result.status.value == "unknown"
        assert result.fills == ()
        assert reason in (result.reason or "")


def test_protection_order_is_reduce_only_and_cached():
    transport = FakeTransport()
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    order = ProtectionOrder(
        client_order_id="protect-1",
        symbol="BTCUSDT",
        side="SELL",
        quantity=Decimal("0.01"),
        stop_price=Decimal("49000"),
    )
    first = port.submit_protection(order)
    second = port.submit_protection(order)
    assert first.status == "submitted" and second == first
    assert len(transport.calls) == 1
    assert transport.calls[0][2]["reduceOnly"] == "true"
    assert transport.calls[0][2]["type"] == "STOP_MARKET"


def test_close_position_protection_omits_quantity_and_reduce_only():
    transport = FakeTransport()
    port = BinanceDemoExecutionPort("key", "secret", enabled=True, transport=transport)
    order = ProtectionOrder(
        client_order_id="protect-close-1",
        symbol="BTCUSDT",
        side="SELL",
        quantity=Decimal("0.01"),
        stop_price=Decimal("49000"),
        close_position=True,
    )

    result = port.submit_protection(order)

    assert result.status == "submitted"
    params = transport.calls[0][2]
    assert params["closePosition"] == "true"
    assert "quantity" not in params
    assert "reduceOnly" not in params
