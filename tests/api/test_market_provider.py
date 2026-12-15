import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from apps.api.market_provider import PublicMarketProvider
from packages.market_data.binance import PublicDataUnavailable


class FailingCollector:
    async def collect_once(self):
        raise PublicDataUnavailable(451, "region_unavailable", "/fapi/v1/time")


def test_public_provider_surfaces_mainnet_unavailability_without_fallback_data():
    provider = PublicMarketProvider(FailingCollector(), ttl_seconds=60)

    health = asyncio.run(provider("health"))
    universe = asyncio.run(provider("universe"))
    account = asyncio.run(provider("account"))

    assert health["source"] == "binance_usdm_public"
    assert health["status"] == "unavailable"
    assert health["market_data"]["code"] == "region_unavailable"
    assert universe["items"] == []
    assert universe["status"] == "unavailable"
    assert account["equity"] is None
    assert account["positions"] is None


class SnapshotCollector:
    async def collect_once(self):
        return SimpleNamespace(exchange_time_ms=1_800_000_000_000)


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
