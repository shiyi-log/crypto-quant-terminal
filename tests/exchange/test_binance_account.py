from __future__ import annotations

import asyncio
import hashlib
import hmac
from decimal import Decimal
from urllib.parse import urlencode

import pytest

from packages.exchange.binance_account import (
    AccountReadDisabled,
    BinanceAccountClient,
    BinanceAccountCredentials,
    BinanceRequestError,
    signed_query,
)


class FakeTransport:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def get(self, path: str, params: dict[str, str]) -> object:
        self.calls.append((path, params))
        response = self.responses[path]
        if isinstance(response, Exception):
            raise response
        return response


def test_signed_query_is_deterministic_and_does_not_mutate_input() -> None:
    source = {"symbol": "BTCUSDT", "limit": "10"}
    signed = signed_query(
        source, api_secret="secret", timestamp_ms=1_700_000_000_000, recv_window_ms=5_000
    )
    assert source == {"symbol": "BTCUSDT", "limit": "10"}
    assert signed["timestamp"] == "1700000000000"
    assert signed["recvWindow"] == "5000"
    assert signed["signature"] == "14d4536e5eee980c81c04b8944c9e5305652d8a579332ba2b6c97d1de8c332f0"
    assert list(signed) == ["limit", "recvWindow", "symbol", "timestamp", "signature"]
    wire_query = urlencode(list(signed.items())[:-1])
    assert (
        signed["signature"]
        == hmac.new(b"secret", wire_query.encode("utf-8"), hashlib.sha256).hexdigest()
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "http://demo-fapi.binance.com",
        "https://fapi.binance.com",
        "https://example.com",
        "https://user:pass@demo-fapi.binance.com",
        "https://demo-fapi.binance.com/path",
        "https://demo-fapi.binance.com?target=other",
        "https://demo-fapi.binance.com:444",
    ],
)
def test_credentials_reject_non_demo_or_ambiguous_hosts(base_url: str) -> None:
    with pytest.raises(ValueError, match="Binance Demo HTTPS host"):
        BinanceAccountCredentials("key", "secret", base_url=base_url)


def test_credentials_allow_only_demo_https_origin() -> None:
    credentials = BinanceAccountCredentials(
        "key", "secret", base_url="https://demo-fapi.binance.com:443/"
    )
    assert credentials.base_url == "https://demo-fapi.binance.com:443/"


def test_disabled_client_rejects_before_transport() -> None:
    transport = FakeTransport({"/fapi/v3/account": {}})
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"), transport=transport, clock_ms=lambda: 1
    )

    async def run() -> None:
        with pytest.raises(AccountReadDisabled):
            await client.account()

    asyncio.run(run())
    assert transport.calls == []


def test_account_positions_orders_fills_and_income_are_parsed() -> None:
    transport = FakeTransport(
        {
            "/fapi/v3/account": {
                "totalUnrealizedProfit": "1.25",
                "assets": [{"asset": "USDT", "walletBalance": "1000", "availableBalance": "900"}],
                "positions": [
                    {
                        "symbol": "BTCUSDT",
                        "positionAmt": "0.01",
                        "entryPrice": "50000",
                        "markPrice": "50100",
                        "unrealizedProfit": "1",
                        "leverage": "5",
                        "isolated": "true",
                    }
                ],
            },
            "/fapi/v1/openOrders": [
                {
                    "symbol": "BTCUSDT",
                    "orderId": 3,
                    "clientOrderId": "q-3",
                    "status": "NEW",
                    "side": "BUY",
                    "type": "LIMIT",
                    "origQty": "0.01",
                    "executedQty": "0",
                    "avgPrice": "0",
                    "updateTime": 7,
                    "reduceOnly": False,
                }
            ],
            "/fapi/v1/userTrades": [
                {
                    "symbol": "BTCUSDT",
                    "id": 8,
                    "orderId": 3,
                    "side": "BUY",
                    "price": "50000",
                    "qty": "0.01",
                    "commission": "0.02",
                    "commissionAsset": "USDT",
                    "realizedPnl": "0",
                    "time": 9,
                }
            ],
            "/fapi/v1/income": [
                {
                    "symbol": "BTCUSDT",
                    "incomeType": "FUNDING_FEE",
                    "income": "-0.1",
                    "asset": "USDT",
                    "time": 10,
                    "tranId": "11",
                }
            ],
        }
    )
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        assert (await client.positions())[0].unrealized_pnl == Decimal("1")
        assert (await client.open_orders("BTCUSDT"))[0].order_id == "3"
        trade_page = await client.user_trades("BTCUSDT")
        income_page = await client.income_history(income_type="FUNDING_FEE")
        assert trade_page.items[0].commission == Decimal("0.02")
        assert income_page.items[0].income == Decimal("-0.1")
        assert not trade_page.truncated
        assert not income_page.truncated

    asyncio.run(run())
    assert all("signature" in params for _, params in transport.calls)


def test_malformed_response_is_rejected() -> None:
    transport = FakeTransport({"/fapi/v3/account": {"positions": "bad"}})
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        with pytest.raises(BinanceRequestError):
            await client.positions()

    asyncio.run(run())


def test_user_trades_and_income_report_full_limit_as_truncated() -> None:
    trade = {
        "symbol": "BTCUSDT",
        "id": 8,
        "orderId": 3,
        "side": "BUY",
        "price": "50000",
        "qty": "0.01",
        "commission": "0.02",
        "commissionAsset": "USDT",
        "realizedPnl": "0",
        "time": 9,
    }
    income = {
        "symbol": "BTCUSDT",
        "incomeType": "FUNDING_FEE",
        "income": "-0.1",
        "asset": "USDT",
        "time": 10,
        "tranId": "11",
    }
    transport = FakeTransport(
        {
            "/fapi/v1/userTrades": [trade, trade],
            "/fapi/v1/income": [income, income],
        }
    )
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        trades = await client.user_trades("BTCUSDT", limit=2)
        incomes = await client.income_history(limit=2)
        assert len(trades.items) == 2 and trades.truncated
        assert len(incomes.items) == 2 and incomes.truncated
        with pytest.raises(ValueError, match="limit must be"):
            await client.user_trades("BTCUSDT", limit=1001)

    asyncio.run(run())


def test_snapshot_exposes_truncated_history_and_queried_fill_symbols() -> None:
    account = {
        "totalUnrealizedProfit": "1.25",
        "assets": [{"asset": "USDT", "walletBalance": "1000", "availableBalance": "900"}],
        "positions": [],
    }
    trade = {
        "symbol": "BTCUSDT",
        "id": 8,
        "orderId": 3,
        "side": "BUY",
        "price": "50000",
        "qty": "0.01",
        "commission": "0.02",
        "commissionAsset": "USDT",
        "realizedPnl": "0",
        "time": 9,
    }
    income = {
        "symbol": "BTCUSDT",
        "incomeType": "FUNDING_FEE",
        "income": "-0.1",
        "asset": "USDT",
        "time": 10,
        "tranId": "11",
    }
    transport = FakeTransport(
        {
            "/fapi/v3/account": account,
            "/fapi/v1/openOrders": [],
            "/fapi/v1/userTrades": [trade],
            "/fapi/v1/income": [income],
        }
    )
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        snapshot = await client.snapshot(symbols=("BTCUSDT",), limit=1)
        assert snapshot.fill_symbols == ("BTCUSDT",)
        assert snapshot.fills_truncated
        assert snapshot.income_truncated

    asyncio.run(run())


@pytest.mark.parametrize(
    ("account_payload", "message"),
    [
        ({"assets": [], "positions": []}, "USDT asset"),
        ({"positions": []}, "missing assets"),
        (
            {
                "assets": [{"asset": "USDT", "walletBalance": "100", "availableBalance": "100"}],
                "totalUnrealizedProfit": "0",
            },
            "missing positions",
        ),
        (
            {"assets": [{"asset": "USDT"}], "positions": [], "totalUnrealizedProfit": "0"},
            "invalid Decimal field walletBalance",
        ),
        (
            {
                "assets": [{"asset": "USDT", "walletBalance": "100", "availableBalance": "100"}],
                "positions": [],
            },
            "invalid Decimal field totalUnrealizedProfit",
        ),
        (
            {
                "assets": [{"asset": "USDT", "walletBalance": "100", "availableBalance": "100"}],
                "positions": [
                    {
                        "symbol": "BTCUSDT",
                        "positionAmt": "1",
                        "entryPrice": "1",
                        "markPrice": "1",
                        "unRealizedProfit": "2",
                    }
                ],
                "totalUnrealizedProfit": "0",
            },
            "invalid Decimal field unrealizedProfit",
        ),
    ],
)
def test_snapshot_fails_closed_when_required_account_fields_are_missing(account_payload, message):
    transport = FakeTransport({"/fapi/v3/account": account_payload})
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        with pytest.raises(BinanceRequestError, match=message):
            await client.snapshot()

    asyncio.run(run())


def test_trade_missing_commission_or_realized_pnl_is_rejected():
    transport = FakeTransport({
        "/fapi/v1/userTrades": [{
            "symbol": "BTCUSDT",
            "id": 8,
            "orderId": 3,
            "side": "BUY",
            "price": "50000",
            "qty": "0.01",
            "commissionAsset": "USDT",
            "time": 9,
        }]
    })
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"),
        enabled=True,
        transport=transport,
        clock_ms=lambda: 1,
    )

    async def run() -> None:
        with pytest.raises(BinanceRequestError, match="required accounting evidence"):
            await client.user_trades("BTCUSDT")

    asyncio.run(run())


def test_demo_audit_reads_only_signed_queries_and_parses_v3_positions():
    transport = FakeTransport({
        "/fapi/v3/account": {
            "totalUnrealizedProfit": "2",
            "assets": [{"asset":"USDT", "walletBalance":"100", "availableBalance":"80"}],
            "positions": [{"symbol":"BTCUSDT", "positionSide":"LONG", "positionAmt":"1",
                           "unrealizedProfit":"2"}],
        },
        "/fapi/v3/positionRisk": [{"symbol":"BTCUSDT", "positionSide":"LONG", "positionAmt":"1",
                                   "entryPrice":"10", "markPrice":"12", "unRealizedProfit":"2"}],
        "/fapi/v3/balance": [{"asset":"USDT", "balance":"100", "availableBalance":"80"}],
        "/fapi/v1/openOrders": [],
        "/fapi/v1/openAlgoOrders": [{"algoId": 10, "clientAlgoId":"protect", "algoStatus":"NEW",
            "symbol":"BTCUSDT", "positionSide":"LONG", "side":"SELL", "orderType":"STOP_MARKET",
            "quantity":"1", "triggerPrice":"9", "closePosition":False, "reduceOnly":False}],
        "/fapi/v1/userTrades": [], "/fapi/v1/income": [],
    })
    client = BinanceAccountClient(BinanceAccountCredentials("key","secret"), enabled=True,
                                  transport=transport, include_checks=True)
    snapshot = asyncio.run(client.snapshot())
    assert snapshot.positions[0].position_side == "LONG"
    assert snapshot.risk_positions[0].entry_price == Decimal("10")
    assert snapshot.usdt_balance == (Decimal("100"), Decimal("80"))
    assert snapshot.algo_orders[0].stop_price == Decimal("9")
    assert snapshot.algo_orders[0].position_side == "LONG"
    assert {path for path, _ in transport.calls} == set(transport.responses)
    assert all("signature" in params for _, params in transport.calls)


def test_failed_regular_order_query_cannot_confirm_an_empty_snapshot():
    transport = FakeTransport({
        "/fapi/v3/account": {
            "totalUnrealizedProfit": "0", "positions": [],
            "assets": [{"asset": "USDT", "walletBalance": "1", "availableBalance": "1"}],
        },
        "/fapi/v1/openOrders": BinanceRequestError("unavailable", status=400),
    })
    client = BinanceAccountClient(
        BinanceAccountCredentials("key", "secret"), enabled=True,
        transport=transport, include_checks=True,
    )
    with pytest.raises(BinanceRequestError, match="unavailable"):
        asyncio.run(client.snapshot())
    with pytest.raises(BinanceRequestError, match="unavailable"):
        asyncio.run(client.open_orders("BTCUSDT"))


def test_failed_cross_checks_do_not_become_empty_snapshots():
    transport = FakeTransport({
        "/fapi/v3/account": {"totalUnrealizedProfit":"0", "positions":[],
            "assets":[{"asset":"USDT", "walletBalance":"1", "availableBalance":"1"}]},
        "/fapi/v1/openOrders": [], "/fapi/v1/income": [],
        "/fapi/v3/positionRisk": BinanceRequestError("unavailable"),
        "/fapi/v3/balance": [], "/fapi/v1/openAlgoOrders": [{"algoStatus":"NEW"}],
    })
    client = BinanceAccountClient(BinanceAccountCredentials("key","secret"), enabled=True,
                                  transport=transport, include_checks=True)
    snapshot = asyncio.run(client.snapshot())
    assert snapshot.risk_positions is None and snapshot.algo_orders is None
    assert snapshot.usdt_balance is None
    assert snapshot.wallet_balance == 1
