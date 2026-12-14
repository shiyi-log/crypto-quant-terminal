import asyncio
from decimal import Decimal

from apps.collector.service import PublicMarketCollector, select_universe
from packages.market_data.models import (
    ContractManifest,
    ContractManifestEntry,
    FundingRate,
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
