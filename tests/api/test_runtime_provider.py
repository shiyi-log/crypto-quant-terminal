from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from apps.config import DemoConfig
from apps.api.runtime_provider import RuntimeReadinessProvider
from apps.config import PaperConfig, RuntimeConfig


class StubMarket:
    async def __call__(self, name: str):
        if name == "health":
            return {
                "source": "binance_usdm_public",
                "read_only": True,
                "as_of_ms": None,
                "status": "unavailable",
                "connected": False,
                "provider_configured": True,
                "market_data": {"code": "region_unavailable"},
            }
        return {"source": "binance_usdm_public", "items": [], "status": "unavailable"}


def test_runtime_provider_preserves_market_unavailability_and_runtime_blockers():
    provider = RuntimeReadinessProvider(
        market=StubMarket(),
        config=RuntimeConfig(paper=PaperConfig(enabled=True)),
    )

    health = asyncio.run(provider("health"))
    assert health["status"] == "unavailable"
    assert health["market_data"]["code"] == "region_unavailable"
    assert health["runtime"]["can_trade"] is False
    assert "paper_engine_not_composed" not in health["runtime"]["blockers"]
    assert health["runtime"]["services"]["paper"]["state"] == "composed_not_running"


def test_runtime_provider_exposes_configured_strategy_without_fake_runs():
    provider = RuntimeReadinessProvider(market=StubMarket(), config=RuntimeConfig())

    strategies = asyncio.run(provider("strategies"))
    runs = asyncio.run(provider("runs"))
    modes = asyncio.run(provider("modes"))

    assert strategies["status"] == "configured_not_running"
    assert strategies["items"][0]["id"] == "cross_sectional_momentum_v1"
    assert runs["status"] == "not_started"
    assert runs["items"] == []
    assert {item["mode"] for item in modes["items"]} == {"paper", "demo", "live"}
    assert all(item["orders_sent"] is False for item in modes["items"])


def test_runtime_provider_allows_explicit_service_state():
    provider = RuntimeReadinessProvider(
        market=StubMarket(),
        config=RuntimeConfig(),
        service_states={
            "orders": lambda: {
                "source": "paper_ledger",
                "read_only": True,
                "as_of_ms": 123,
                "status": "ok",
                "items": [{"client_order_id": "paper-1"}],
            }
        },
    )

    orders = asyncio.run(provider("orders"))
    assert orders["status"] == "ok"
    assert orders["items"] == [{"client_order_id": "paper-1"}]


def test_demo_account_exposes_truncated_history_and_fill_query_scope(monkeypatch):
    from apps.api import runtime_provider as runtime_module

    snapshot = SimpleNamespace(
        fetched_at_ms=123,
        wallet_balance=Decimal("1000"),
        available_balance=Decimal("900"),
        total_unrealized_pnl=Decimal("0"),
        positions=(),
        open_orders=(),
        fills=(),
        income=(),
        fill_symbols=("BTCUSDT",),
        fills_truncated=True,
        income_truncated=False,
    )

    class StubClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def snapshot(self):
            return snapshot

        async def close(self):
            pass

    monkeypatch.setenv("BINANCE_DEMO_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", "test-secret")
    monkeypatch.setattr(runtime_module, "BinanceAccountClient", StubClient)
    provider = RuntimeReadinessProvider(
        market=StubMarket(),
        config=RuntimeConfig(demo=DemoConfig(enabled=True, account_read_enabled=True)),
    )

    account = asyncio.run(provider._demo_account())

    assert account["status"] == "partial"
    assert account["fill_query_symbols"] == ["BTCUSDT"]
    assert account["fill_query_scope"] == "requested_symbols_open_orders_and_nonzero_positions"
    assert account["fills_truncated"] is True
    assert account["income_truncated"] is False
    assert account["history_page_truncated"] is True
    assert account["history_reconciliation_safe"] is False
    assert account["account_reconciliation_complete"] is False
    assert account["reason"] == "account_history_truncated"
