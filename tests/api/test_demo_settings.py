"""Exercise the real settings API without a Keychain or an exchange connection."""

import asyncio
import sqlite3
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from apps.api.demo_credentials import DemoCredentialStore, DemoCredentialStoreError
from apps.api.main import create_app
from apps.api.runtime_provider import RuntimeReadinessProvider
from apps.config import ReconciliationConfig, RuntimeConfig
from apps.execution import ExecutionService, SQLiteWorkflowStore
from apps.supervisor.main import build_status
from packages.execution import (
    CancelOrder,
    FallbackIntent,
    OrderIntent,
    OrderStatus,
    OrderWorkflow,
    ProtectionOrder,
    SubmitLimit,
    SubmitMarket,
    UrllibDemoTransport,
)

SETTINGS = "/api/v1/settings/demo"
ENABLE = {"enabled": True, "account_read_enabled": True, "order_submission_enabled": True}


class MemoryKeychain(DemoCredentialStore):
    """Replace only the macOS security subprocess with an in-memory equivalent."""

    def __init__(self):
        super().__init__()
        self.items = {
            "api-key": "fixture-key",
            "api-secret": "fixture-secret",
            "account-read-enabled": "1",
        }

    @property
    def available(self):
        return True

    def _run(self, args, *, stdin=None):
        key = args[args.index("-a") + 1].split(":")[-1]
        if args[0] == "add-generic-password":
            self.items[key] = stdin.splitlines()[0] if stdin else args[args.index("-w") + 1]
        elif key not in self.items:
            raise DemoCredentialStoreError("keychain_item_missing", missing=True)
        elif args[0] == "find-generic-password":
            return self.items[key]
        else:
            assert args[0] == "delete-generic-password"
            del self.items[key]
        return ""


def runtime(store):
    return RuntimeReadinessProvider(config=RuntimeConfig(), credential_store=store)


def api(provider):
    return TestClient(create_app(provider, demo_settings_handler=provider.handle_demo_settings))


def grant_payload(client):
    return {**ENABLE, "settings_revision": client.get(SETTINGS).json()["settings_revision"]}


async def fresh_market(name):
    assert name == "health"
    return {"status": "ok", "connected": True, "source": "binance_usdm_public"}


@pytest.fixture
def standby(tmp_path, monkeypatch):
    transport = Mock(side_effect=AssertionError("待命期间禁止访问交易所"))
    monkeypatch.setattr(UrllibDemoTransport, "request", transport)
    monkeypatch.setattr("apps.api.runtime_provider.BinanceAccountClient", transport)
    provider = RuntimeReadinessProvider(
        market=fresh_market,
        config=RuntimeConfig(),
        credential_store=MemoryKeychain(),
        demo_workflow_dir=tmp_path / "demo",
    )
    yield provider
    transport.assert_not_called()


@pytest.mark.parametrize("granted", [False, True])
def test_standby_health_uses_real_service_without_rechecking_keychain(standby, monkeypatch, granted):
    provider = standby
    store = provider.credential_store
    if granted:
        provider.configure_demo_settings(**ENABLE)
    with api(provider) as client:
        assert client.get("/health").json()["status"] == "ok"
        runtime = provider.demo_execution
        assert isinstance(runtime.service, ExecutionService)
        assert runtime.service.blocked()
        assert isinstance(runtime.store, SQLiteWorkflowStore)
        assert runtime.store.durable
        assert runtime.store.load_all() == ()
        settings = client.get(SETTINGS).json()
        modes = client.get("/api/v1/modes").json()["items"]
        demo_mode = next(item for item in modes if item["mode"] == "demo")
        for item in (settings, demo_mode):
            assert item["order_submission_enabled"] is granted
            assert item["execution_composed"] is True
            assert item["execution_ready"] is False
            assert item["execution_blocker"] == "demo_execution_standby"
        assert demo_mode["state"] == "standby"
        assert not any(item["orders_sent"] for item in modes)
        assert client.post("/api/v1/orders", json={}).status_code == 405
        store.save_submission_permission(None)
        with monkeypatch.context() as guard:
            keychain = Mock(wraps=store._run)
            guard.setattr(store, "_run", keychain)
            guard.setattr(runtime.store, "load_all", lambda: pytest.fail("健康检查不应访问 SQLite"))
            for path in ("/health", "/api/v1/health"):
                response = client.get(path)
                keychain.assert_not_called()
                assert response.status_code == 200
                health = response.json()
                assert health["status"] == "ok"
                assert health["runtime"]["can_trade"] is False
                assert health["runtime"]["blockers"] == []
                demo = health["runtime"]["services"]["demo"]
                assert demo["state"] == "standby"
                assert demo["execution_composed"] is True
                assert demo["execution_ready"] is False
                assert demo["permission_rechecked"] is False
        old_port = provider.demo_execution_port
        assert client.get(SETTINGS).json()["order_submission_enabled"] is False
        assert not old_port.enabled
        assert provider.demo_execution.service.blocked()
        assert provider.demo_execution.store.load_all() == ()
    assert provider.demo_execution is None
    with pytest.raises(sqlite3.ProgrammingError):
        runtime.store.load_all()


def test_health_preserves_demo_blockers_without_startup_or_keychain_access(monkeypatch):
    store = MemoryKeychain()
    provider = RuntimeReadinessProvider(market=fresh_market, credential_store=store)
    provider.configure_demo_settings(**ENABLE)
    store.save_submission_permission(None)
    client = api(provider)
    with monkeypatch.context() as guard:
        keychain = Mock(wraps=store._run)
        guard.setattr(store, "_run", keychain)
        for path in ("/health", "/api/v1/health"):
            response = client.get(path)
            keychain.assert_not_called()
            assert response.status_code == 200
            health = response.json()
            assert health["status"] == "degraded"
            assert health["runtime"]["can_trade"] is False
            assert "demo_execution_not_composed" in health["runtime"]["blockers"]
            demo = health["runtime"]["services"]["demo"]
            assert demo["execution_ready"] is False
            assert demo["permission_rechecked"] is False
    assert provider.demo_settings()["order_submission_enabled"] is False
    assert not provider.demo_execution_port.enabled


@pytest.mark.parametrize("state", [OrderStatus.LIMIT_OPEN, OrderStatus.QUARANTINED])
def test_standby_restores_work_without_advancing_or_exposing_it(standby, state):
    intent = OrderIntent("local-only", "BTCUSDT", "BUY", Decimal(1), Decimal(1), Decimal(9), 1, 2)
    workflow = OrderWorkflow(
        intent, state, quarantine_reason="private" if state is OrderStatus.QUARANTINED else None,
    )
    with api(standby):
        standby.demo_execution.store.save(workflow)
    with api(standby) as client:
        response = client.get("/health")
        assert "local-only" not in response.text and "private" not in response.text
        health = response.json()
        assert health["status"] == "degraded"
        assert health["runtime"]["blockers"] == ["demo_execution_recovery_required"]
        assert health["runtime"]["services"]["demo"]["execution_composed"]
        settings = client.get(SETTINGS).json()
        assert settings["execution_blocker"] == "demo_execution_recovery_required"
        assert standby.demo_execution.service.workflows == (workflow,)
        assert standby.demo_execution.store.load_all() == (workflow,)


def test_standby_blocks_all_venue_writes_even_with_a_persisted_grant(standby):
    standby.configure_demo_settings(**ENABLE)
    with api(standby):
        port = standby.demo_execution_port
        assert port.enabled
        service = standby.demo_execution.service
        intent = OrderIntent("local-only", "BTCUSDT", "BUY", Decimal(1), Decimal(1), Decimal(9), 1, 2)
        assert service.start(intent).transition.workflow.status is OrderStatus.BLOCKED
        assert port.dispatch(SubmitLimit(intent)).status == "blocked"
        fallback = FallbackIntent("fb", "local-only", "BTCUSDT", "BUY", Decimal(1), False, 2)
        assert port.dispatch(SubmitMarket(fallback)).status == "blocked"
        assert port.dispatch(CancelOrder("local-only", None, "BTCUSDT", 3)).status == "blocked"
        stop = ProtectionOrder("stop", "BTCUSDT", "SELL", Decimal(1), Decimal(8))
        assert port.submit_protection(stop).status == "blocked"
    assert not port.enabled


@pytest.mark.parametrize("granted", [True, False])
@pytest.mark.parametrize("change", ["account-read-enabled", "api-key"])
def test_external_read_revocation_or_rotation_detaches_the_old_service(standby, granted, change):
    if granted:
        standby.configure_demo_settings(**ENABLE)
    with api(standby) as client:
        previous = standby.demo_execution_port
        standby.credential_store.items[change] = "0" if change == "account-read-enabled" else "new"
        modes = client.get("/api/v1/modes").json()["items"]
        demo = next(item for item in modes if item["mode"] == "demo")
        assert not demo["enabled"]
        assert not demo["execution_composed"]
        assert not previous.enabled
        assert standby.demo_execution is None


def test_corrupt_workflow_store_preserves_other_faults_and_public_market(standby):
    standby.config = replace(standby.config, reconciliation=ReconciliationConfig(enabled=True))
    with api(standby) as client:
        assert client.get("/health").json()["runtime"]["blockers"] == [
            "account_reconciliation_not_composed"
        ]
        path = standby.demo_execution.store.path
    with sqlite3.connect(path) as database:
        database.execute("INSERT INTO execution_workflows VALUES ('bad', 1, 'secret', 'bad', 1)")
    database.close()
    with api(standby) as client:
        response = client.get("/api/v1/health")
        assert "secret" not in response.text and path not in response.text
        health = response.json()
        assert health["status"] == "degraded" and health["connected"]
        assert health["runtime"]["blockers"] == [
            "demo_workflow_store_unavailable", "account_reconciliation_not_composed"
        ]
        assert not health["runtime"]["services"]["demo"]["execution_composed"]
        assert client.get(SETTINGS).json()["execution_blocker"] == "demo_workflow_store_unavailable"

        async def offline(name):
            return {"status": "unavailable", "market_data": {"code": "region_unavailable"}}

        standby.market = offline
        outage = client.get("/health").json()
        assert outage["status"] == "unavailable"
        assert outage["runtime"]["blockers"] == health["runtime"]["blockers"]


def test_standby_rejects_storage_that_cannot_open_and_recovers_on_restart(standby):
    standby.demo_workflow_dir.write_text("unrelated file")
    with api(standby) as client:
        health = client.get("/health").json()
        assert health["status"] == "degraded"
        assert health["runtime"]["blockers"] == ["demo_workflow_store_unavailable"]
        assert standby.demo_workflow_dir.read_text() == "unrelated file"
    standby.demo_workflow_dir.unlink()
    with api(standby) as client:
        assert client.get("/health").json()["status"] == "ok"


def test_standby_never_uses_an_invalidated_credential_store(standby, monkeypatch):
    standby.configure_demo_settings(**ENABLE)
    with api(standby) as client:
        old_port = standby.demo_execution_port
        with monkeypatch.context() as guard:
            guard.setattr(
                standby.credential_store, "_run",
                Mock(side_effect=DemoCredentialStoreError("keychain_operation_failed")),
            )
            response = client.get(SETTINGS).json()
            assert response["status"] == "unavailable"
            assert response["execution_blocker"] == "demo_credentials_unavailable"
            assert not response["execution_ready"] and not old_port.enabled
            assert standby.demo_execution is None
            assert not standby.config.demo.account_read_enabled
            health = client.get("/health").json()
            assert health["status"] == "degraded"
            assert health["runtime"]["blockers"] == ["demo_credentials_unavailable"]
        recovered = client.get(SETTINGS).json()
        assert recovered["execution_composed"] and not recovered["execution_ready"]
        assert not recovered["order_submission_enabled"]
        assert client.get("/health").json()["status"] == "ok"


def test_settings_bind_and_release_the_active_workflow_store(standby):
    with api(standby) as client:
        original = standby.demo_execution.store.path
        assert "fixture" not in original
        assert client.post(SETTINGS, json=grant_payload(client)).is_success
        old_port = standby.demo_execution_port
        assert old_port.enabled and standby.demo_execution.service.blocked()
        assert standby.demo_execution.store.path == original
        standby.configure_demo_settings(api_key="new-key", api_secret="new-secret")
        assert not old_port.enabled
        assert not standby.demo_execution_port.enabled
        assert standby.demo_execution.store.path != original
        assert standby.demo_execution.service.workflows == ()
        standby.configure_demo_settings(enabled=False, account_read_enabled=False)
        assert standby.demo_execution is None
        assert client.get("/health").json()["runtime"]["services"]["demo"]["state"] == "disabled"
        standby.configure_demo_settings(account_read_enabled=True)
        assert standby.demo_execution.service.blocked()
        standby.clear_demo_settings()
        assert standby.demo_execution is None


def test_local_switch_persists_but_cannot_enable_automatic_or_live_trading():
    store = MemoryKeychain()
    client = api(runtime(store))
    assert client.get(SETTINGS).json()["order_submission_enabled"] is False
    result = client.post(SETTINGS, json=grant_payload(client))
    assert result.status_code == 200
    assert "fixture-secret" not in result.text
    assert "fixture-key" not in result.text
    assert result.json()["order_submission_enabled"] is True
    restored = runtime(store)
    settings = restored.demo_settings()
    assert settings["order_submission_enabled"] is True
    assert settings["execution_ready"] is False
    assert settings["execution_blocker"] == "demo_execution_not_composed"
    status = build_status(restored.config)
    assert status["services"]["demo"]["order_submission_enabled"] is True
    assert status["can_trade"] is False
    modes = {item["mode"]: item for item in asyncio.run(restored("modes"))["items"]}
    assert modes["demo"]["state"] == "blocked"
    assert modes["demo"]["order_submission_enabled"] is True
    assert modes["live"]["enabled"] is False
    assert not any(item["orders_sent"] for item in modes.values())
    assert api(restored).post("/api/v1/orders", json={}).status_code == 405


def test_switch_controls_demo_adapter_and_revokes_existing_permission(monkeypatch):
    from packages.execution import UrllibDemoTransport

    calls = []

    def fake_request(self, method, path, params, headers):
        calls.append((self.base_url, method, path))
        return {"orderId": 31, "status": "NEW"}

    monkeypatch.setattr(UrllibDemoTransport, "request", fake_request)
    store = MemoryKeychain()
    provider = runtime(store)
    client = api(provider)
    assert client.post(SETTINGS, json=grant_payload(client)).status_code == 200
    assert calls == []
    port = provider.demo_execution_port
    intent = OrderIntent(
        client_order_id="fixture-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        quantity_step=Decimal("1"),
        limit_price=Decimal("1"),
        created_at_ms=1,
        timeout_at_ms=2,
    )
    assert port.dispatch(SubmitLimit(intent)).status == "submitted"
    assert calls == [("https://demo-fapi.binance.com", "POST", "/fapi/v1/order")]
    response = client.post(SETTINGS, json={**ENABLE, "order_submission_enabled": False})
    assert response.json()["order_submission_enabled"] is False
    assert not port.enabled
    assert not runtime(store).demo_execution_port.enabled


@pytest.mark.parametrize(
    "changes",
    [
        {"enabled": False},
        {"account_read_enabled": False},
        {"order_submission_enabled": "true"},
        {"api_key": "new-key", "api_secret": "new-secret"},
    ],
)
def test_invalid_enable_does_not_mutate_settings(changes):
    store = MemoryKeychain()
    before = dict(store.items)
    client = api(runtime(store))
    result = client.post(SETTINGS, json={**grant_payload(client), **changes})
    assert result.status_code == 422
    assert store.items == before


def test_read_disable_key_rotation_and_deletion_revoke_submission():
    store = MemoryKeychain()
    provider = runtime(store)
    provider.configure_demo_settings(**ENABLE)
    provider.configure_demo_settings(enabled=False, account_read_enabled=False)
    client = api(provider)
    assert client.post(SETTINGS, json=grant_payload(client)).status_code == 422
    provider.configure_demo_settings(account_read_enabled=True)
    assert runtime(store).demo_settings()["order_submission_enabled"] is False
    provider.configure_demo_settings(**ENABLE)
    provider.configure_demo_settings(api_key="other", api_secret="other-secret")
    assert runtime(store).demo_settings()["order_submission_enabled"] is False
    provider.configure_demo_settings(**ENABLE)
    provider.clear_demo_settings()
    assert not provider.config.demo.order_submission_enabled
    assert not provider.demo_execution_port.enabled
    assert store.items == {}


def test_stale_grant_does_not_authorize_another_account_or_env_fallback(monkeypatch):
    store = MemoryKeychain()
    runtime(store).configure_demo_settings(**ENABLE)
    store.items["api-key"] = "replacement"
    assert runtime(store).demo_settings()["order_submission_enabled"] is False
    monkeypatch.setenv("BINANCE_DEMO_API_KEY", store.items.pop("api-key"))
    monkeypatch.setenv("BINANCE_DEMO_API_SECRET", store.items.pop("api-secret"))
    provider = runtime(store)
    assert provider.config.demo.order_submission_enabled is False
    client = api(provider)
    assert client.post(SETTINGS, json=grant_payload(client)).status_code == 422


def test_activating_account_reads_keeps_private_routes_authenticated():
    provider = runtime(MemoryKeychain())
    provider.configure_demo_settings(enabled=False, account_read_enabled=False)
    client = TestClient(
        create_app(
            provider,
            private_read_required=lambda: provider.config.demo.account_read_enabled,
            private_read_token="test-only",
            demo_settings_handler=provider.handle_demo_settings,
        )
    )
    assert client.get("/api/v1/risk").status_code == 200
    assert client.post(SETTINGS, json={**ENABLE, "order_submission_enabled": False}).is_success
    assert client.get("/api/v1/risk").status_code == 401
    assert client.get("/api/v1/risk", headers={"Authorization": "Bearer test-only"}).is_success


def test_marker_write_failure_never_enables_submission(monkeypatch):
    store = MemoryKeychain()
    provider = runtime(store)
    original = store._run

    def write_error(args, **kwargs):
        if args[0] == "add-generic-password":
            raise DemoCredentialStoreError("keychain_operation_failed")
        return original(args, **kwargs)

    monkeypatch.setattr(store, "_run", write_error)
    client = api(provider)
    assert client.post(SETTINGS, json=grant_payload(client)).status_code == 503
    assert not provider.demo_execution_port.enabled
    assert not runtime(store).demo_settings()["order_submission_enabled"]


def test_revoked_marker_disables_running_adapter_and_clears_settings():
    store = MemoryKeychain()
    provider = runtime(store)
    provider.configure_demo_settings(**ENABLE)
    port = provider.demo_execution_port
    store.save_submission_permission(None)
    assert provider.demo_settings()["order_submission_enabled"] is False
    assert not port.enabled
    assert not provider.config.demo.order_submission_enabled


def test_bad_local_origin_cannot_enable_demo_submission():
    store = MemoryKeychain()
    client = api(runtime(store))
    result = client.post(
        SETTINGS, json=grant_payload(client), headers={"Origin": "https://example.org"}
    )
    assert result.status_code == 403
    assert not runtime(store).demo_settings()["order_submission_enabled"]


def test_order_adapter_checks_permission_before_each_request(monkeypatch):
    from packages.execution import UrllibDemoTransport

    store = MemoryKeychain()
    provider = runtime(store)
    provider.configure_demo_settings(**ENABLE)
    port = provider.demo_execution_port
    monkeypatch.setattr(
        UrllibDemoTransport, "request", lambda *a: pytest.fail("unexpected transport")
    )
    store.items["account-read-enabled"] = "0"
    intent = OrderIntent(
        client_order_id="revoked",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        quantity_step=Decimal("1"),
        limit_price=Decimal("1"),
        created_at_ms=1,
        timeout_at_ms=2,
    )
    assert port.dispatch(SubmitLimit(intent)).status == "blocked"


def test_outdated_page_cannot_grant_submission_after_rotation_or_revocation():
    provider = runtime(MemoryKeychain())
    client = api(provider)
    old = client.get(SETTINGS).json()
    grant = {**ENABLE, "settings_revision": old.get("settings_revision")}
    provider.configure_demo_settings(api_key="new-account", api_secret="new-secret")
    assert client.post(SETTINGS, json=grant).status_code == 422
    assert not provider.demo_execution_port.enabled
    assert client.post(SETTINGS, json=ENABLE).status_code == 422
    grant["settings_revision"] = client.get(SETTINGS).json()["settings_revision"]
    accepted = client.post(SETTINGS, json=grant)
    assert accepted.status_code == 200
    grant["settings_revision"] = accepted.json()["settings_revision"]
    assert client.post(SETTINGS, json={**ENABLE, "order_submission_enabled": False}).is_success
    assert client.post(SETTINGS, json=grant).status_code == 422
    assert not provider.demo_execution_port.enabled


def demo_snapshot():
    from time import time_ns
    from packages.exchange.binance_account import BinanceAccountSnapshot
    return BinanceAccountSnapshot(time_ns() // 1_000_000, Decimal(15), Decimal(14), Decimal(1),
        (), (), (), (), (), False, False, algo_orders=(), risk_positions=(),
        usdt_balance=(Decimal(15), Decimal(14)))


@pytest.mark.parametrize("change", ["account-read-enabled", "api-key"])
def test_authenticated_account_audit_uses_one_read_and_does_not_send_commands(
    standby, monkeypatch, change
):
    from unittest.mock import AsyncMock

    reader = Mock()
    reader.return_value.snapshot = AsyncMock(return_value=demo_snapshot())
    reader.return_value.close = AsyncMock()
    monkeypatch.setattr("apps.api.runtime_provider.BinanceAccountClient", reader)
    with TestClient(create_app(standby, private_read_required=True, private_read_token="fixture")) as client:
        assert client.get("/api/v1/reconciliation").status_code == 401
        assert client.get("/health").json()["runtime"]["can_trade"] is False
        reader.assert_not_called()
        client.headers.update({"Authorization":"Bearer fixture"})
        audit = client.get("/api/v1/reconciliation").json()
        assert audit["status"] == "partial" and audit["protection"]["status"] == "not_applicable"
        assert "equity" not in audit and "account_id" not in audit
        account = client.get("/api/v1/account").json()
        assert account["reconciliation"] == audit and account["equity"] == "16"
        risk = client.get("/api/v1/risk").json()
        assert risk["allow_increase"] is False and risk["protection"] == audit["protection"]
        for name in ("orders", "fills", "fees"):
            response = client.get(f"/api/v1/{name}").json()
            assert response["items"] == [] and response["as_of_ms"] == audit["as_of_ms"]
        reader.assert_called_once()
        assert reader.call_args.kwargs["include_checks"] is True
        assert standby.demo_execution.store.load_all() == ()
        assert standby._account_cache is not None
        standby.credential_store.items[change] = "0" if change == "account-read-enabled" else "new"
        invalidated = client.get("/api/v1/account").json()
        assert invalidated["status"] == "disabled"
        assert invalidated["equity"] is None and invalidated["positions"] is None
        assert standby._account_cache is None
        assert standby.demo_execution is None
        reader.assert_called_once()


@pytest.mark.parametrize("event", ["revoked", "failure", "stale"])
def test_account_evidence_invalidated_before_response(standby, monkeypatch, event):
    from unittest.mock import AsyncMock

    async def read():
        if event == "revoked":
            standby.credential_store.items["api-key"] = "changed"
        if event == "failure":
            raise ValueError("sensitive upstream message")
        result = demo_snapshot()
        return replace(result, fetched_at_ms=1) if event == "stale" else result

    reader = Mock()
    reader.return_value.snapshot = read
    reader.return_value.close = AsyncMock()
    monkeypatch.setattr("apps.api.runtime_provider.BinanceAccountClient", reader)
    with api(standby) as client:
        response = client.get("/api/v1/reconciliation")
        assert response.status_code == 200 and "sensitive" not in response.text
        audit = response.json()
        assert audit["status"] in {"disabled", "unavailable", "unknown"}
        assert audit["protection"]["status"] == "unknown"
        assert audit["allow_increase"] is False
        assert "equity" not in audit
        reader.return_value.close.assert_awaited_once()
