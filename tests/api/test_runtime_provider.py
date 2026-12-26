from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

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


def test_demo_fills_are_unknown_when_no_symbols_were_queried(tmp_path, monkeypatch):
    from apps.api import runtime_provider
    from apps.api.demo_credentials import DemoCredentials
    from packages.exchange.binance_account import BinanceAccountSnapshot

    store = Mock()
    store.load.return_value = DemoCredentials("test-key", "test-secret")
    store.load_account_read_enabled.return_value = True
    store.submission_enabled.return_value = False
    provider = RuntimeReadinessProvider(
        market=StubMarket(),
        config=RuntimeConfig(),
        credential_store=store,
        demo_workflow_dir=tmp_path / "demo",
    )
    monkeypatch.setattr(
        runtime_provider,
        "time",
        SimpleNamespace(time_ns=lambda: 90_000 * 1_000_000),
    )
    snapshot = BinanceAccountSnapshot(
        90_000,
        Decimal(15),
        Decimal(14),
        Decimal(1),
        (),
        (),
        (),
        (),
        (),
        False,
        False,
        algo_orders=(),
        risk_positions=(),
        usdt_balance=(Decimal(15), Decimal(14)),
    )
    client = Mock(snapshot=AsyncMock(return_value=snapshot), close=AsyncMock())
    monkeypatch.setattr(runtime_provider, "BinanceAccountClient", Mock(return_value=client))

    provider.start()
    try:
        fills = asyncio.run(provider("fills"))
    finally:
        provider.close()

    assert fills["status"] == "unknown"
    assert fills["items"] == []
    assert fills["reason"] == "fill_query_scope_empty"
    assert fills["history_reconciliation_safe"] is False
    client.snapshot.assert_awaited_once()


@pytest.mark.parametrize("failed", [False, True])
def test_concurrent_account_reads_share_slow_snapshot_or_failure(tmp_path, monkeypatch, failed):
    from apps.api import runtime_provider
    from apps.api.demo_credentials import DemoCredentials
    from packages.exchange.binance_account import BinanceAccountSnapshot

    store = Mock()
    store.load.return_value = DemoCredentials("test-key", "test-secret")
    store.load_account_read_enabled.return_value = True
    store.submission_enabled.return_value = False
    provider = RuntimeReadinessProvider(
        market=StubMarket(), config=RuntimeConfig(), credential_store=store,
        demo_workflow_dir=tmp_path / "demo",
    )
    clock_ms = 90_000
    monkeypatch.setattr(runtime_provider, "time", SimpleNamespace(time_ns=lambda: clock_ms * 1_000_000))

    async def read():
        nonlocal clock_ms
        observed = clock_ms
        await asyncio.sleep(0)
        clock_ms += 12_000
        if failed:
            raise TimeoutError
        return BinanceAccountSnapshot(
            observed, Decimal(15), Decimal(14), Decimal(1), (), (), (), (), (), False, False,
            algo_orders=(), risk_positions=(), usdt_balance=(Decimal(15), Decimal(14)),
        )

    client = Mock(snapshot=AsyncMock(side_effect=read), close=AsyncMock())
    monkeypatch.setattr(runtime_provider, "BinanceAccountClient", Mock(return_value=client))

    async def check():
        account, risk, orders = await asyncio.gather(
            provider("account"), provider("risk"), provider("orders")
        )
        client.snapshot.assert_awaited_once()
        client.close.assert_awaited_once()
        assert account["status"] == orders["status"] == ("unavailable" if failed else "partial")
        assert account["as_of_ms"] == risk["as_of_ms"] == orders["as_of_ms"] == (
            None if failed else 90_000
        )
        # 已过短缓存窗口的快照及失败结果都不能影响下一批独立请求。
        await provider("account")
        assert client.snapshot.await_count == 2

    provider.start()
    try:
        asyncio.run(check())
    finally:
        provider.close()


@pytest.mark.parametrize("algo", [False, True])
@pytest.mark.parametrize("in_flight", [False, True])
def test_account_and_risk_stop_coverage_expires(tmp_path, monkeypatch, algo, in_flight):
    from apps.api import runtime_provider
    from apps.api.demo_credentials import DemoCredentials
    from packages.exchange.binance_account import BinanceAccountSnapshot, BinanceOrder, BinancePosition

    store = Mock()
    store.load.return_value = DemoCredentials("test-key", "test-secret")
    store.load_account_read_enabled.return_value = True
    store.submission_enabled.return_value = False
    provider = RuntimeReadinessProvider(
        market=StubMarket(), config=RuntimeConfig(), credential_store=store,
        demo_workflow_dir=tmp_path / "demo",
    )
    clock_ms = 90_000
    monkeypatch.setattr(runtime_provider, "time", SimpleNamespace(time_ns=lambda: clock_ms * 1_000_000))
    position = BinancePosition(
        "BTCUSDT", Decimal(1), Decimal(100), Decimal(101), Decimal(1), None, None, "BOTH",
    )
    stop = BinanceOrder(
        "BTCUSDT", "1", "stop", "NEW", "SELL", "STOP_MARKET", Decimal(1), Decimal(0),
        None, clock_ms, True, position_side="BOTH", stop_price=Decimal(95), good_till_ms=91_000,
    )

    def expire():
        nonlocal clock_ms
        clock_ms = stop.good_till_ms

    async def read():
        if in_flight:
            # 采集任务完成后、等待者恢复前，唯一的止损单恰好到期。
            asyncio.get_running_loop().call_soon(expire)
        return BinanceAccountSnapshot(
            clock_ms, Decimal(15), Decimal(14), Decimal(1), (position,), () if algo else (stop,),
            (), (), (), False, False, algo_orders=(stop,) if algo else (),
            risk_positions=(position,), usdt_balance=(Decimal(15), Decimal(14)),
        )

    client = Mock(snapshot=AsyncMock(side_effect=read), close=AsyncMock())
    monkeypatch.setattr(runtime_provider, "BinanceAccountClient", Mock(return_value=client))

    async def check():
        nonlocal clock_ms
        if in_flight:
            account, risk = await asyncio.gather(provider("account"), provider("risk"))
            assert account["reconciliation"]["protection"]["status"] == "unknown"
            assert risk["protection"]["status"] == "unknown"
            assert not risk["allow_increase"]
            client.snapshot.assert_awaited_once()
            return
        first = await provider("account")
        assert first["reconciliation"]["protection"]["status"] == "covered"
        clock_ms = 90_999
        audit, risk = await asyncio.gather(provider("reconciliation"), provider("risk"))
        assert risk["protection"]["status"] == "covered"
        for payload in (first, first["reconciliation"], audit, risk):
            assert payload["expires_at_ms"] == stop.good_till_ms
        client.snapshot.assert_awaited_once()
        clock_ms = stop.good_till_ms
        account, risk = await asyncio.gather(provider("account"), provider("risk"))
        assert account["reconciliation"]["protection"]["status"] == "missing"
        assert risk["protection"]["status"] == "missing"
        assert "protection_missing" in risk["reasons"]
        assert account["reconciliation"]["expires_at_ms"] == risk["expires_at_ms"] == clock_ms + 60_001
        assert not risk["allow_increase"]
        assert client.snapshot.await_count == 2

    provider.start()
    try:
        asyncio.run(check())
    finally:
        provider.close()


def test_local_order_expiry_invalidates_cached_reconciliation(tmp_path, monkeypatch):
    from apps.api import runtime_provider
    from apps.api.demo_credentials import DemoCredentials
    from packages.exchange.binance_account import BinanceAccountSnapshot, BinanceOrder
    from packages.execution import OrderIntent, OrderStatus, OrderWorkflow

    store = Mock()
    store.load.return_value = DemoCredentials("test-key", "test-secret")
    store.load_account_read_enabled.return_value = True
    store.submission_enabled.return_value = False
    provider = RuntimeReadinessProvider(
        market=StubMarket(), config=RuntimeConfig(), credential_store=store,
        demo_workflow_dir=tmp_path / "demo",
    )
    clock_ms = 60_900
    monkeypatch.setattr(runtime_provider, "time", SimpleNamespace(time_ns=lambda: clock_ms * 1_000_000))
    workflow = OrderWorkflow(
        OrderIntent("local", "BTCUSDT", "BUY", Decimal(2), Decimal(1), Decimal(95), 500, 3000),
        OrderStatus.LIMIT_OPEN, venue_order_id="8", last_observed_at_ms=900,
    )
    order = BinanceOrder(
        "BTCUSDT", "8", "local", "NEW", "BUY", "LIMIT", Decimal(2), Decimal(0),
        None, 1000, False, position_side="BOTH",
    )

    async def read():
        return BinanceAccountSnapshot(
            clock_ms, Decimal(15), Decimal(14), Decimal(0), (), (order,),
            (), (), (), False, False, algo_orders=(), risk_positions=(),
            usdt_balance=(Decimal(15), Decimal(14)),
        )

    client = Mock(snapshot=AsyncMock(side_effect=read), close=AsyncMock())
    monkeypatch.setattr(runtime_provider, "BinanceAccountClient", Mock(return_value=client))

    def status(audit):
        return next(row["status"] for row in audit["items"] if row["id"] == "orders")

    async def check():
        nonlocal clock_ms
        account = await provider("account")
        assert status(account["reconciliation"]) == "matched"
        risk = await provider("risk")
        client.snapshot.assert_awaited_once()
        clock_ms += 1
        audit = await provider("reconciliation")
        assert status(audit) == "unknown"
        assert client.snapshot.await_count == 2
        for result in (account, account["reconciliation"], risk):
            assert result["expires_at_ms"] == clock_ms
        assert audit["expires_at_ms"] == clock_ms + 60_001
        assert status(await provider("reconciliation")) == "unknown"
        assert client.snapshot.await_count == 2

    provider.start()
    try:
        monkeypatch.setattr(provider.demo_execution.store, "load_all", lambda: (workflow,))
        asyncio.run(check())
    finally:
        provider.close()
