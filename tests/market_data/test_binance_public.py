from __future__ import annotations

from decimal import Decimal
import asyncio

import pytest

from packages.market_data.binance import (
    AiohttpPublicTransport,
    BinanceUsdMSource,
    _manifest_entry,
)
from packages.market_data.models import INTERVAL_MS, SUPPORTED_INTERVALS


class FakeTransport:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, params))
        response = self.responses[path]
        return response(params) if callable(response) else response


def test_parses_trade_and_mark_klines_without_floating_point_conversion():
    transport = FakeTransport({
        "/fapi/v1/klines": [[
            1_800_000_000_000, "1.00000001", "1.3", "0.9", "1.2", "123.456789",
            1_800_000_899_999, "987.654321", 17, "10", "11", "0",
        ]],
        "/fapi/v1/markPriceKlines": [[
            1_800_000_000_000, "1", "1.3", "0.9", "1.2", 1_800_000_899_999,
        ]],
    })
    source = BinanceUsdMSource(transport, clock_ms=lambda: 1_800_001_000_000_000_000)

    trade = asyncio.run(source.candles("BTCUSDT", "15m", now_ms=1_800_001_000_000))[0]
    mark = asyncio.run(source.candles(
        "BTCUSDT", "15m", mark_price=True, now_ms=1_800_001_000_000,
    ))[0]

    assert trade.close == Decimal("1.2")
    assert trade.base_volume == Decimal("123.456789")
    assert trade.quote_volume == Decimal("987.654321")
    assert trade.trade_count == 17
    assert trade.taker_buy_base == Decimal("10")
    assert trade.taker_buy_quote == Decimal("11")
    assert trade.kind == "trade" and trade.is_closed
    assert mark.close == Decimal("1.2")
    assert mark.base_volume == Decimal("0")
    assert mark.quote_volume is None and mark.trade_count is None
    assert mark.taker_buy_base is None and mark.taker_buy_quote is None
    assert mark.kind == "mark" and mark.is_closed
    assert [call[0] for call in transport.calls] == [
        "/fapi/v1/klines", "/fapi/v1/markPriceKlines",
    ]


def test_mark_kline_uses_close_time_after_ignored_volume_in_full_response():
    transport = FakeTransport({"/fapi/v1/markPriceKlines": [[
        1_800_000_000_000, "1", "1.3", "0.9", "1.2", "0",
        1_800_000_899_999, "0", 0, "0", "0", "0",
    ]]})
    source = BinanceUsdMSource(transport)
    mark, = asyncio.run(source.candles(
        "BTCUSDT", "15m", mark_price=True, now_ms=1_800_000_899_999,
    ))
    assert mark.close_time_ms == 1_800_000_899_999
    assert not mark.is_closed
    assert mark.kind == "mark" and mark.base_volume == Decimal("0")
    assert mark.quote_volume is None and mark.trade_count is None


@pytest.mark.parametrize(("interval", "step"), [("1m", 60_000), ("5m", 300_000)])
def test_historical_intervals_preserve_taker_fields_without_expanding_public_universe(interval, step):
    start = 1_800_000_000_000
    transport = FakeTransport({"/fapi/v1/klines": [[
        start, "100", "102", "99", "101", "12.5", start + step - 1,
        "1250", 23, "7.5", "755", "0",
    ]]})
    source = BinanceUsdMSource(transport, clock_ms=lambda: (start + 2 * step) * 1_000_000)

    candle, = asyncio.run(source.candles(
        "BTCUSDT", interval, now_ms=start + 2 * step,
        start_time_ms=start, end_time_ms=start + step - 1,
    ))

    assert candle.is_closed
    assert candle.open_time_ms == start
    assert candle.close_time_ms == start + step - 1
    assert candle.taker_buy_base == Decimal("7.5")
    assert candle.taker_buy_quote == Decimal("755")
    assert transport.calls == [("/fapi/v1/klines", {
        "symbol": "BTCUSDT", "interval": interval, "limit": 500,
        "startTime": start, "endTime": start + step - 1,
    })]
    assert INTERVAL_MS[interval] == step
    assert SUPPORTED_INTERVALS == ("15m", "1h", "4h", "1d")


def test_rejects_truncated_mark_kline_instead_of_guessing_the_close_time():
    transport = FakeTransport({"/fapi/v1/markPriceKlines": [[
        1_800_000_000_000, "1", "1.3", "0.9", "1.2", 1_800_000_899_999, "0",
    ]]})
    with pytest.raises(ValueError, match="invalid shape"):
        asyncio.run(BinanceUsdMSource(transport).candles("BTCUSDT", "15m", mark_price=True))


def test_public_adapter_reads_mark_funding_and_current_lifecycle_filters():
    now = 1_800_000_000_000
    transport = FakeTransport({
        "/fapi/v1/premiumIndex": {
            "symbol": "ETHUSDT", "markPrice": "2500.12", "indexPrice": "2500.00",
            "lastFundingRate": "-0.0001", "nextFundingTime": now + 3_600_000, "time": now,
        },
        "/fapi/v1/fundingRate": [{
            "symbol": "ETHUSDT", "fundingTime": now - 8 * 3_600_000,
            "fundingRate": "0.000125", "markPrice": "2499.99",
        }],
        "/fapi/v1/exchangeInfo": {"symbols": [{
            "symbol": "ETHUSDT", "status": "TRADING", "contractType": "PERPETUAL",
            "quoteAsset": "USDT", "marginAsset": "USDT", "onboardDate": now - 100 * 86_400_000,
            "deliveryDate": 4133404800000, "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"},
            ],
        }]},
    })
    source = BinanceUsdMSource(transport, clock_ms=lambda: now * 1_000_000)

    async def collect():
        return (
            await source.mark_price("ETHUSDT"),
            await source.funding_rates("ETHUSDT"),
            await source.contract_manifest(exchange_time_ms=now),
        )

    mark, funding, manifest = asyncio.run(collect())

    assert mark.mark_price == Decimal("2500.12")
    assert mark.index_price == Decimal("2500.00")
    assert mark.last_funding_rate == Decimal("-0.0001")
    assert funding[0].rate == Decimal("0.000125")
    assert ("/fapi/v1/fundingRate", {"symbol": "ETHUSDT", "limit": 1}) in transport.calls
    assert manifest.contracts[0].onboard_time_ms == now - 100 * 86_400_000
    assert manifest.contracts[0].tick_size == Decimal("0.01")
    assert manifest.contracts[0].quantity_step == Decimal("0.001")
    assert manifest.contracts[0].min_notional == Decimal("5")
    assert all(path.startswith("/fapi/v1/") for path, _ in transport.calls)


@pytest.mark.parametrize(("bounds", "expected"), [
    ({"start_time_ms": 0}, {"startTime": 0}),
    ({"end_time_ms": 1_800_000_000_000}, {"endTime": 1_800_000_000_000}),
    ({"start_time_ms": 1_800_000_000_000, "end_time_ms": 1_800_000_000_000},
     {"startTime": 1_800_000_000_000, "endTime": 1_800_000_000_000}),
])
def test_funding_history_forwards_only_supplied_inclusive_bounds(bounds, expected):
    transport = FakeTransport({"/fapi/v1/fundingRate": [{
        "symbol": "ETHUSDT", "fundingTime": 1_800_000_000_000,
        "fundingRate": "-0.000125", "markPrice": "2499.99",
    }]})
    rows = asyncio.run(BinanceUsdMSource(transport).funding_rates("ETHUSDT", limit=1000, **bounds))
    assert rows[0].rate == Decimal("-0.000125")
    assert transport.calls == [
        ("/fapi/v1/fundingRate", {"symbol": "ETHUSDT", "limit": 1000, **expected}),
    ]


@pytest.mark.parametrize(("start", "end"), [
    (-1, None), (None, -1), (True, None), (None, 1.5), (2, 1),
])
def test_funding_history_rejects_invalid_bounds_before_request(start, end):
    transport = FakeTransport({"/fapi/v1/fundingRate": []})
    with pytest.raises(ValueError):
        asyncio.run(BinanceUsdMSource(transport).funding_rates(
            "ETHUSDT", start_time_ms=start, end_time_ms=end,
        ))
    assert transport.calls == []


@pytest.mark.parametrize("funding_time", [99, 201])
def test_funding_history_rejects_observations_outside_requested_range(funding_time):
    transport = FakeTransport({"/fapi/v1/fundingRate": [{
        "symbol": "ETHUSDT", "fundingTime": funding_time, "fundingRate": "-0.000125",
    }]})
    with pytest.raises(ValueError, match="outside"):
        asyncio.run(BinanceUsdMSource(transport).funding_rates(
            "ETHUSDT", start_time_ms=100, end_time_ms=200,
        ))


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", None, True])
def test_rejects_non_finite_or_non_numeric_exchange_values(bad):
    transport = FakeTransport({"/fapi/v1/markPriceKlines": [[
        1_800_000_000_000, bad, "1.3", "0.9", "1.2", 1_800_000_899_999,
    ]]})
    source = BinanceUsdMSource(transport)

    with pytest.raises(ValueError):
        asyncio.run(source.candles("BTCUSDT", "15m", mark_price=True, now_ms=1_800_001_000_000))


def test_manifest_uses_exchange_filters_and_keeps_unknown_lifecycle_time_unknown():
    contract = _manifest_entry({
        "symbol": "XRPUSDT", "status": "TRADING", "contractType": "PERPETUAL",
        "quoteAsset": "USDT", "marginAsset": "USDT", "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
            {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
        ],
    })

    assert contract.onboard_time_ms is None
    assert contract.tick_size == Decimal("0.0001")
    assert contract.min_notional is None


def test_adapter_rejects_non_mainnet_hosts_and_testnet_or_non_fapi_paths():
    with pytest.raises(ValueError, match="only Binance USD-M"):
        AiohttpPublicTransport("https://testnet.binancefuture.com")

    transport = AiohttpPublicTransport()
    with pytest.raises(ValueError, match="outside the USD-M API"):
        asyncio.run(transport.get("/api/v3/ticker/price"))


def test_mark_klines_use_exchange_close_column_and_fixed_batch_cutoff():
    start = 1_800_000_000_000
    cutoff = start + 899_900
    close = start + 899_999
    transport = FakeTransport({
        "/fapi/v1/markPriceKlines": [[
            start, "1", "1.3", "0.9", "1.2", "0", close, "0", 0, "0", "0", "0",
        ]],
    })
    source = BinanceUsdMSource(transport, clock_ms=lambda: (close + 1_000) * 1_000_000)
    candle, = asyncio.run(source.candles("BTCUSDT", "15m", mark_price=True, now_ms=cutoff))
    assert transport.calls[0][1]["endTime"] == cutoff
    assert candle.close_time_ms == close
    assert not candle.is_closed


def test_live_observation_fetch_time_records_receipt_after_transport():
    start = 1_800_000_000_000
    received = start

    def delayed(response):
        def reply(params):
            nonlocal received
            received += 500
            return response
        return reply

    transport = FakeTransport({
        "/fapi/v1/ticker/24hr": delayed([{
            "symbol": "BTCUSDT", "quoteVolume": "1234", "closeTime": start + 400,
        }]),
        "/fapi/v1/premiumIndex": delayed({
            "symbol": "BTCUSDT", "markPrice": "100", "time": start + 900,
        }),
        "/fapi/v1/fundingRate": delayed([{
            "symbol": "BTCUSDT", "fundingTime": start + 1_400, "fundingRate": "0.0001",
        }]),
    })
    source = BinanceUsdMSource(transport, clock_ms=lambda: received * 1_000_000)
    ticker, = asyncio.run(source.ticker_24h())
    mark = asyncio.run(source.mark_price("BTCUSDT"))
    funding, = asyncio.run(source.funding_rates("BTCUSDT"))
    assert ticker.fetched_at_ms == start + 500
    assert mark.fetched_at_ms == start + 1_000
    assert funding.fetched_at_ms == start + 1_500
    assert mark.event_time_ms == start + 900


class PublicSession:
    """Provide only the HTTP boundary. Run real transport parsing and retry logic."""

    def __init__(self, *results):
        self.results = iter(results)
        self.paths = []

    def get(self, path, **kwargs):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        self.paths.append(path)

        @asynccontextmanager
        async def response():
            result = next(self.results)
            if isinstance(result, BaseException):
                raise result

            async def read():
                return b"upstream detail"

            async def payload():
                return {"serverTime": 1800000000000}

            yield SimpleNamespace(status=result, headers={}, read=read, json=payload,
                                  raise_for_status=lambda: None)

        return response()


@pytest.mark.parametrize("status,code", [
    (418, "ip_banned"), (429, "rate_limited"), (451, "region_unavailable"),
])
def test_public_access_denial_stops_immediately_without_retry(status, code):
    from packages.market_data.binance import PublicDataUnavailable

    transport = AiohttpPublicTransport(retries=2)
    session = transport._session = PublicSession(status, 200)
    with pytest.raises(PublicDataUnavailable) as caught:
        asyncio.run(BinanceUsdMSource(transport).server_time())
    assert session.paths == ["/fapi/v1/time"]
    assert caught.value.code == code and caught.value.status == status
    assert caught.value.attempts == 1


@pytest.mark.parametrize("failure", [ConnectionResetError("private"), TimeoutError("private"), 503])
def test_public_get_recovers_transient_failure_on_same_endpoint(failure):
    transport = AiohttpPublicTransport(retries=1)
    session = transport._session = PublicSession(failure, 200)
    assert asyncio.run(BinanceUsdMSource(transport).server_time()) == 1800000000000
    assert session.paths == ["/fapi/v1/time", "/fapi/v1/time"]


def test_exhausted_connector_resets_report_only_safe_details():
    import aiohttp
    from packages.market_data.binance import PublicDataUnavailable

    transport = AiohttpPublicTransport(retries=1)
    reset = aiohttp.ClientConnectorError(None, ConnectionResetError(54, "private"))
    session = transport._session = PublicSession(reset, reset, 200)
    with pytest.raises(PublicDataUnavailable) as caught:
        asyncio.run(BinanceUsdMSource(transport).server_time())
    assert caught.value.status is None
    assert caught.value.code == "connection_reset"
    assert caught.value.attempts == len(session.paths) == 2
    assert "private" not in str(caught.value)


def test_certificate_error_is_not_retried_as_a_reset():
    import ssl
    import aiohttp
    from packages.market_data.binance import PublicDataUnavailable

    transport = AiohttpPublicTransport(retries=1)
    cert = aiohttp.ClientConnectorCertificateError(None, ssl.CertificateError("private"))
    session = transport._session = PublicSession(cert, 200)
    with pytest.raises(PublicDataUnavailable) as caught:
        asyncio.run(BinanceUsdMSource(transport).server_time())
    assert caught.value.code == "tls_error"
    assert caught.value.attempts == len(session.paths) == 1
