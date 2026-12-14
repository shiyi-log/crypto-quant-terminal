import asyncio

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
