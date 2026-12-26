import asyncio
import threading
from decimal import Decimal

import pytest

from apps.collector.service import VOLATILITY_HISTORY_BARS, PublicMarketCollector, select_universe
from packages.market_data.models import (
    Candle,
    ContractManifest,
    ContractManifestEntry,
    FundingRate,
    INTERVAL_MS,
    MarkPrice,
    Ticker24h,
)


def contract(symbol, onboard, *, status="TRADING", contract_type="PERPETUAL", quote="USDT"):
    return ContractManifestEntry(
        symbol, status, contract_type, quote, "USDT", onboard, None,
        Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("5"),
    )


def test_universe_uses_current_tradable_usdt_perpetuals_and_point_in_time_age():
    now = 1_800_000_000_000
    old = now - 100 * 24 * 60 * 60_000
    manifest = ContractManifest("binance_usdm", now, now, (
        contract("AAAUSDT", old),
        contract("BBBUSD", old, quote="USD"),
        contract("NEWUSDT", now - 10 * 24 * 60 * 60_000),
        contract("OFFUSDT", old, status="SETTLING"),
        contract("TYPEUSDT", old, contract_type="CURRENT_QUARTER"),
        contract("UNKUSDT", None),
        contract("ZETUSDT", old),
    ))
    tickers = tuple(Ticker24h(symbol, Decimal(volume), now, now) for symbol, volume in (
        ("AAAUSDT", "10"), ("BBBUSD", "999"), ("NEWUSDT", "9999"),
        ("OFFUSDT", "999"), ("TYPEUSDT", "999"), ("UNKUSDT", "999"),
        ("ZETUSDT", "10"),
    ))

    assert select_universe(manifest, tickers, as_of_ms=now, limit=50) == (
        "AAAUSDT", "ZETUSDT",
    )
    assert select_universe(manifest, tickers, as_of_ms=now, limit=1) == ("AAAUSDT",)


class FakeSource:
    def __init__(self, now):
        self.now = now
        self.request_count = 0

    async def server_time(self):
        return self.now

    async def contract_manifest(self, exchange_time_ms):
        old = exchange_time_ms - 100 * 24 * 60 * 60_000
        entries = tuple(contract(f"C{i:02d}USDT", old) for i in range(2))
        return ContractManifest("binance_usdm", exchange_time_ms, exchange_time_ms, entries)

    async def ticker_24h(self):
        return tuple(Ticker24h(
            f"C{i:02d}USDT", Decimal(2 - i), self.now, self.now
        ) for i in range(2))

    async def candles(self, symbol, interval, *, limit, mark_price, now_ms):
        self.request_count += 1
        return ()

    async def mark_price(self, symbol):
        self.request_count += 1
        return MarkPrice(symbol, Decimal("1"), Decimal("1"), None, None, self.now, self.now)

    async def funding_rates(self, symbol, *, limit):
        self.request_count += 1
        return (FundingRate(symbol, self.now - 60_000, Decimal("0.0001"), None, self.now),)


def test_collector_returns_explicit_empty_series_and_quality_without_fallback_data():
    now = 1_800_000_000_000
    source = FakeSource(now)
    collector = PublicMarketCollector(
        source, max_symbols=1, min_listing_age_ms=0,
        clock_ms=lambda: now * 1_000_000,
    )

    batch = asyncio.run(collector.collect_once())

    assert batch.source == "binance_usdm"
    assert batch.selected_symbols == ()
    assert batch.symbols == ()
    assert batch.universe_quality == "incomplete"
    assert batch.volatility_assessments[0].state == "unknown"
    assert batch.volatility_assessments[0].data_quality == "missing"
    assert source.request_count == 1


def test_event_loop_remains_responsive_during_volatility_assessment(monkeypatch):
    async def check():
        collector = PublicMarketCollector(FakeSource(1_800_000_000_000))
        assess = collector._assess_universe
        loop = asyncio.get_running_loop()
        responded = threading.Event()

        def slow_assessment(symbols, histories):
            loop.call_soon_threadsafe(responded.set)
            assert responded.wait(1), "volatility calculation blocked the API event loop"
            return assess(symbols, histories)

        monkeypatch.setattr(collector, "_assess_universe", slow_assessment)
        batch = await collector.collect_once()
        assert batch.universe_quality == "incomplete"

    asyncio.run(check())


class DelayedSource(FakeSource):
    """Exchange clock advances while collecting, independent of the host wall clock."""

    def __init__(self, now, mark_offset_ms):
        super().__init__(now)
        self.elapsed_ms = 0
        self.mark_offset_ms = mark_offset_ms
        self.candle_cutoffs = []

    async def ticker_24h(self):
        self.elapsed_ms = 300
        return (Ticker24h("C00USDT", Decimal("2"), self.now + 200, self.now + 300),)

    async def candles(self, symbol, interval, *, limit, mark_price, now_ms):
        self.candle_cutoffs.append(now_ms)
        self.elapsed_ms += 1000
        if interval != "15m" or mark_price:
            return ()
        step = INTERVAL_MS["15m"]
        boundary = self.now // step * step
        return tuple(
            Candle(
                symbol, interval, end - step, end - 1,
                Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"),
                Decimal("1"), Decimal("1"), 1, True,
            )
            for end in range(boundary - (VOLATILITY_HISTORY_BARS - 1) * step, boundary + 1, step)
        )

    async def mark_price(self, symbol):
        self.elapsed_ms += 1000
        received = self.now + self.elapsed_ms
        return MarkPrice(
            symbol, Decimal("1"), Decimal("1"), None, None,
            received + self.mark_offset_ms, received,
        )

    async def funding_rates(self, symbol, *, limit):
        self.elapsed_ms += 1000
        received = self.now + self.elapsed_ms
        return (FundingRate(symbol, received - 300, Decimal("0.0001"), None, received),)


@pytest.mark.parametrize(
    ("offset_ms", "state", "reasons"),
    [
        (-200, "fresh", ()),
        (1, "invalid", ("observation_from_future",)),
        (-60_001, "stale", ("freshness_budget_exceeded",)),
    ],
)
def test_observation_clock_advances_without_changing_candle_cutoff(offset_ms, state, reasons):
    # The first clock sample is just before the next 15m boundary.
    start = 1_800_000_000_000 - 100
    source = DelayedSource(start, offset_ms)
    collector = PublicMarketCollector(
        source, max_symbols=1, min_listing_age_ms=0,
        clock_ms=lambda: (start + 3_600_000) * 1_000_000,
        monotonic_ns=lambda: source.elapsed_ms * 1_000_000,
    )

    batch = asyncio.run(collector.collect_once())

    assert batch.exchange_time_ms == start
    assert set(source.candle_cutoffs) == {start}
    snapshot, = batch.symbols
    assert snapshot.candles[-1].close_time_ms == start // 900_000 * 900_000 - 1
    assert snapshot.quality_for("candles:15m").state == "fresh"
    assert snapshot.quality_for("ticker_24h").state == "fresh"
    assert snapshot.quality_for("funding").state == "fresh"
    report = snapshot.quality_for("mark_price")
    assert report.state == state
    assert report.reasons == reasons
    assert report.as_of_ms == snapshot.mark_price.event_time_ms
    assert report.age_ms == -offset_ms


@pytest.mark.parametrize("status, code", [
    (418, "ip_banned"), (429, "rate_limited"), (451, "region_unavailable"), (None, "tls_error"),
])
def test_exchange_restriction_during_history_blocks_entire_batch_and_stops_queue(status, code):
    from packages.market_data.binance import PublicDataUnavailable

    class Restricted(FakeSource):
        async def candles(self, *args, **kwargs):
            self.request_count += 1
            raise PublicDataUnavailable(status, code, "/fapi/v1/klines")

    source = Restricted(1_800_000_000_000)
    collector = PublicMarketCollector(source, max_symbols=2, concurrency=1)
    with pytest.raises(PublicDataUnavailable) as failed:
        asyncio.run(collector.collect_once())
    assert failed.value.stops_batch and (failed.value.status, failed.value.code) == (status, code)
    assert source.request_count == 1


def test_recoverable_history_failure_keeps_other_contracts_in_the_queue():
    from packages.market_data.binance import PublicDataUnavailable

    class Degraded(FakeSource):
        async def candles(self, symbol, *args, **kwargs):
            self.request_count += 1
            if symbol == "C00USDT":
                raise PublicDataUnavailable(503, "http_error", "/fapi/v1/klines")
            return ()

    source = Degraded(1_800_000_000_000)
    batch = asyncio.run(PublicMarketCollector(source, max_symbols=2, concurrency=1).collect_once())
    assert source.request_count == 2
    assert [row.data_quality for row in batch.volatility_assessments] == ["unknown", "missing"]


@pytest.mark.parametrize("status, code", [
    (418, "ip_banned"), (429, "rate_limited"), (451, "region_unavailable"), (None, "tls_error"),
])
def test_exchange_denial_stops_other_symbols_before_their_next_page(status, code):
    from packages.market_data.binance import PublicDataUnavailable

    class ConcurrentSource(FakeSource):
        async def candles(self, symbol, interval, **kwargs):
            self.request_count += 1
            if symbol == "C01USDT":
                raise PublicDataUnavailable(status, code, "/fapi/v1/klines")
            if "end_time_ms" in kwargs:
                return ()
            # 第一个合约的请求已发出，等第二个合约收到拒绝后才返回一页不足的历史。
            await asyncio.sleep(0)
            return (Candle(
                symbol, interval, self.now - INTERVAL_MS[interval], self.now - 1,
                Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"),
                Decimal("1"), Decimal("1"), 1, True,
            ),)

    source = ConcurrentSource(1_800_000_000_000)
    collector = PublicMarketCollector(source, max_symbols=2, concurrency=2)
    with pytest.raises(PublicDataUnavailable, match=code):
        asyncio.run(collector.collect_once())
    assert source.request_count == 2
