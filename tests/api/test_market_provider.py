import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from apps.api.main import create_app
from apps.api.market_provider import PublicMarketProvider
from packages.market_data.binance import PublicDataUnavailable
from packages.market_data.models import CollectionBatch, ContractManifest


class FailingCollector:
    async def collect_once(self):
        raise PublicDataUnavailable(451, "region_unavailable", "/fapi/v1/time")


def test_public_provider_surfaces_mainnet_unavailability_without_fallback_data():
    provider = PublicMarketProvider(FailingCollector(), ttl_seconds=60)

    universe = asyncio.run(provider("universe"))
    health = asyncio.run(provider("health"))
    account = asyncio.run(provider("account"))

    assert health["source"] == "binance_usdm_public"
    assert health["status"] == "unavailable"
    assert health["market_data"]["code"] == "region_unavailable"
    assert health["market_data"]["message"]
    assert universe["error"]["message"] == health["market_data"]["message"]
    assert universe["items"] == []
    assert universe["status"] == "unavailable"
    assert account["equity"] is None
    assert account["positions"] is None


def snapshot(as_of_ms):
    return CollectionBatch(
        source="binance_usdm", collected_at_ms=time.time_ns() // 1_000_000,
        exchange_time_ms=as_of_ms, manifest=ContractManifest("binance_usdm", as_of_ms, as_of_ms, ()),
        selected_symbols=(), symbols=(), universe_quality="fresh",
    )


class SnapshotCollector:
    async def collect_once(self):
        return snapshot(time.time_ns() // 1_000_000)


class SlowCollector:
    def __init__(self):
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def collect_once(self):
        self.calls += 1
        self.started.set()
        try:
            await self.release.wait()
            return snapshot(time.time_ns() // 1_000_000)
        finally:
            self.closed.set()


def test_both_health_routes_read_only_even_during_a_blocked_refresh():
    async def check():
        collector = SlowCollector()
        app = create_app(PublicMarketProvider(collector))
        paths = ("/health", "/api/v1/health")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path in paths:
                response = await asyncio.wait_for(client.get(path), 0.5)
                assert response.status_code == 200
                health = response.json()
                assert health["status"] == "unavailable" and health["connected"] is False
                assert health["market_data"]["code"] == "no_snapshot"
                assert health["market_data"]["refreshing"] is False
                assert health["as_of_ms"] is None
            await asyncio.sleep(0)
            assert collector.calls == 0
            requests = [asyncio.create_task(client.get(path)) for path in ("/universe", "/signals")]
            await asyncio.wait_for(collector.started.wait(), 1)
            for path in paths:
                response = await asyncio.wait_for(client.get(path), 0.5)
                assert response.status_code == 200
                health = response.json()
                assert health["market_data"]["refreshing"] is True
                assert health["connected"] is False
            collector.release.set()
            universe, signals = await asyncio.gather(*requests)
            assert collector.calls == 1
            assert universe.json()["as_of_ms"] == signals.json()["as_of_ms"]
            for path in paths:
                health = (await client.get(path)).json()
                assert health["as_of_ms"] == universe.json()["as_of_ms"]
                assert health["connected"] is True and health["status"] == "ok"
                assert health["market_data"]["quality"] == "fresh"
                assert health["market_data"]["refreshing"] is False

    asyncio.run(check())


def test_health_is_bound_to_its_path_and_reports_processing_time():
    async def check():
        app = create_app(lambda name: {"endpoint": name})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path in ("/health", "/api/v1/health"):
                response = await client.get(path, params={"name": "universe"})
                assert response.json()["endpoint"] == "health"
                assert float(response.headers["Server-Timing"].removeprefix("health;dur=")) >= 0

    asyncio.run(check())


def test_clock_correction_cannot_make_a_rejected_future_batch_fresh(monkeypatch):
    now = 1_800_000_000_000
    clock = SimpleNamespace(monotonic=lambda: 100, time_ns=lambda: now * 1_000_000)
    monkeypatch.setattr("apps.api.market_provider.time", clock)

    class FutureCollector:
        async def collect_once(self):
            return snapshot(now + 1000)

    provider = PublicMarketProvider(FutureCollector())
    assert asyncio.run(provider("universe"))["status"] == "unavailable"
    now += 2000
    health = asyncio.run(provider("health"))
    assert health["market_data"]["quality"] == "invalid"
    assert health["connected"] is False


def test_clock_rollback_cannot_hide_time_spent_collecting(monkeypatch):
    now = 1_800_000_000_000
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: elapsed, time_ns=lambda: now * 1_000_000)
    monkeypatch.setattr("apps.api.market_provider.time", clock)

    class Collector:
        async def collect_once(self):
            return snapshot(now - 30_000)

    provider = PublicMarketProvider(Collector())
    asyncio.run(provider("universe"))
    elapsed += 16
    now -= 10_000
    health = asyncio.run(provider("health"))
    assert health["market_data"]["quality"] == "stale"
    assert health["market_data"]["age_ms"] == 46_000
    assert health["connected"] is False


def test_expired_snapshot_is_never_reused_while_a_refresh_is_running(monkeypatch):
    now = 1_800_000_000_000
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: elapsed, time_ns=lambda: now * 1_000_000)
    monkeypatch.setattr("apps.api.market_provider.time", clock)

    class RefreshCollector(SlowCollector):
        async def collect_once(self):
            nonlocal elapsed
            if not self.calls:
                self.calls += 1
                elapsed += 26
                return snapshot(now - 26_000)
            await super().collect_once()
            return snapshot(now)

    async def check():
        nonlocal elapsed, now
        collector = RefreshCollector()
        provider = PublicMarketProvider(collector)
        await provider("universe")
        data = (await provider("health"))["market_data"]
        elapsed += 19
        now += 19_000
        pending = asyncio.create_task(provider("universe"))
        await asyncio.wait_for(collector.started.wait(), 1)
        health = await asyncio.wait_for(provider("health"), 0.5)
        assert health["status"] == "unavailable" and health["connected"] is False
        assert health["as_of_ms"] == now - 45_000
        assert health["market_data"]["quality"] == "stale"
        assert health["market_data"]["refreshing"] is True
        assert data["cache_age_ms"] == 0
        assert data["age_ms"] == 26_000
        assert health["market_data"]["cache_age_ms"] == 19_000
        signals = asyncio.create_task(provider("signals"))
        await asyncio.sleep(0)
        assert not signals.done()
        collector.release.set()
        assert (await pending)["as_of_ms"] == (await signals)["as_of_ms"] == now
        assert collector.calls == 2
        # An adjusted wall clock must not extend the local cache's lifetime.
        elapsed += 45
        assert (await provider("health"))["market_data"]["quality"] == "stale"

    asyncio.run(check())


def test_failed_refresh_preserves_last_timestamp_and_retries_once_after_cooldown(monkeypatch):
    now = 1_800_000_000_000
    elapsed = 0
    clock = SimpleNamespace(monotonic=lambda: elapsed, time_ns=lambda: now * 1_000_000)
    monkeypatch.setattr("apps.api.market_provider.time", clock)

    class IntermittentCollector:
        calls = 0

        async def collect_once(self):
            self.calls += 1
            if self.calls == 2:
                raise PublicDataUnavailable(429, "rate_limited", "/fapi/v1/time")
            return snapshot(now)

    collector = IntermittentCollector()
    provider = PublicMarketProvider(collector)
    initial = asyncio.run(provider("universe"))
    elapsed += 50
    now += 50_000
    assert asyncio.run(provider("universe"))["status"] == "unavailable"
    assert asyncio.run(provider("signals"))["items"] == []
    health = asyncio.run(provider("health"))
    assert collector.calls == 2
    assert health["as_of_ms"] == initial["as_of_ms"]
    assert health["connected"] is False and health["market_data"]["quality"] == "stale"
    assert health["market_data"]["code"] == "rate_limited"
    elapsed += 45
    now += 45_000
    assert asyncio.run(provider("universe"))["as_of_ms"] == now
    assert asyncio.run(provider("health"))["connected"] is True
    assert collector.calls == 3


@pytest.mark.parametrize("offset", [-600_000, 600_000])
def test_unusable_exchange_timestamp_cannot_feed_signals_or_trigger_a_retry_storm(offset):
    class InvalidCollector:
        calls = 0

        async def collect_once(self):
            self.calls += 1
            return snapshot(time.time_ns() // 1_000_000 + offset)

    collector = InvalidCollector()
    provider = PublicMarketProvider(collector)
    with patch.object(PublicMarketProvider, "_signals_result") as calculate:
        universe = asyncio.run(provider("universe"))
        assert universe.get("status") == "unavailable"
        assert asyncio.run(provider("signals"))["items"] == []
        calculate.assert_not_called()
    health = asyncio.run(provider("health"))
    assert health["connected"] is False
    assert health["market_data"]["quality"] == ("stale" if offset < 0 else "invalid")
    assert collector.calls == 1


def test_cancelled_request_cannot_cancel_shared_work_but_shutdown_cleans_up():
    async def check():
        collector = SlowCollector()
        provider = PublicMarketProvider(collector)
        app = create_app(provider)
        async with app.router.lifespan_context(app):
            request = asyncio.create_task(provider("universe"))
            await asyncio.wait_for(collector.started.wait(), 1)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert not collector.closed.is_set()
        assert collector.closed.is_set()
        assert (await provider("health"))["market_data"]["refreshing"] is False

    asyncio.run(check())


def test_hung_refresh_releases_collector_and_exposes_timeout_without_waiting_again():
    async def check():
        collector = SlowCollector()
        provider = PublicMarketProvider(collector, ttl_seconds=0.05)
        response = await asyncio.wait_for(provider("universe"), 1)
        assert response["status"] == "unavailable" and collector.closed.is_set()
        assert (await provider("health"))["market_data"]["code"] == "collection_timeout"
        assert (await provider("signals"))["error"]["code"] == "collection_timeout"
        assert collector.calls == 1

    asyncio.run(check())


def test_public_provider_rejects_mixed_decision_timestamps_without_subset_signals():
    provider = PublicMarketProvider(SnapshotCollector(), ttl_seconds=60)
    observations = (
        SimpleNamespace(as_of_ms=1_800_000_000_000),
        SimpleNamespace(as_of_ms=1_800_000_900_000),
    )
    with patch.object(PublicMarketProvider, "_observations", return_value=observations), patch(
        "apps.api.market_provider.calculate_cross_sectional_momentum"
    ) as calculate:
        response = asyncio.run(provider("signals"))

    assert response["status"] == "unavailable"
    assert response["quality"] == "invalid"
    assert response["error"]["code"] == "mixed_decision_ms"
    assert response["items"] == []
    calculate.assert_not_called()


def test_public_endpoint_and_http_status_survive_an_initial_denial():
    provider = PublicMarketProvider(FailingCollector())
    result = asyncio.run(provider("signals"))
    health = asyncio.run(provider("health"))
    for error in (result["error"], health["market_data"]):
        assert error["code"] == "region_unavailable"
        assert error["endpoint"] == "/fapi/v1/time" and error["http_status"] == 451
        assert error["attempts"] == 1
    assert not result["items"] and health["connected"] is False
