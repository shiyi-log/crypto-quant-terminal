"""Exercise the real settings API without a Keychain or an exchange connection."""

import asyncio
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from apps.api.demo_credentials import DemoCredentialStore, DemoCredentialStoreError
from apps.api.main import create_app
from apps.api.runtime_provider import RuntimeReadinessProvider
from apps.config import RuntimeConfig
from apps.supervisor.main import build_status
from packages.execution import OrderIntent, SubmitLimit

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
