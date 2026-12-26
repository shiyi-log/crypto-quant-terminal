import warnings
from decimal import Decimal

from fastapi.testclient import TestClient

from apps.api.main import create_app


def test_default_app_is_empty_unknown_and_reduce_only():
    client = TestClient(create_app())
    assert client.get("/api/v1/health").json()["status"] == "not_configured"
    assert client.get("/health").json()["status"] == "not_configured"
    account = client.get("/api/v1/account").json()
    assert account["source"] == "unknown"
    assert account["equity"] is None
    assert account["positions"] is None
    assert client.get("/api/v1/universe").json()["items"] == []
    assert client.get("/api/v1/signals").json()["items"] == []
    portfolio = client.get("/api/v1/portfolio").json()
    assert portfolio["targets"] == []
    assert portfolio["gross_notional"] is None
    risk = client.get("/api/v1/risk").json()
    assert risk["mode"] == "reduce_only"
    assert risk["allow_increase"] is False
    assert risk["daily_loss"] is None


def test_provider_is_called_by_endpoint_and_decimal_is_lossless():
    calls = []

    def provider(name):
        calls.append(name)
        return {"source": "paper", "endpoint": name, "value": Decimal("1.2300")}

    response = TestClient(create_app(provider)).get("/api/v1/account")
    assert response.status_code == 200
    assert response.json() == {"source": "paper", "endpoint": "account", "value": "1.2300"}
    assert calls == ["account"]


def test_provider_model_values_are_encoded_without_legacy_imports():
    def provider(name):
        return {"source": "paper", "items": [{"symbol": "BTCUSDT", "price": Decimal("100.00")}]}

    response = TestClient(create_app(provider)).get("/api/v1/universe")
    assert response.json()["items"][0]["price"] == "100.00"


def test_provider_failure_is_unavailable():
    def provider(name):
        raise RuntimeError("disconnected")

    response = TestClient(create_app(provider)).get("/api/v1/risk")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "provider_unavailable"


def test_invalid_provider_result_is_contract_error():
    response = TestClient(create_app(lambda name: [])).get("/api/v1/account")
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "provider_contract_invalid"


def test_default_app_exposes_all_audit_resources_as_empty_unknown():
    client = TestClient(create_app())
    for resource in (
        "orders",
        "fills",
        "fees",
        "reconciliation",
        "strategies",
        "runs",
        "modes",
    ):
        response = client.get(f"/api/v1/{resource}")
        assert response.status_code == 200
        payload = response.json()
        assert payload["items"] == []
        assert payload["source"] == "unknown"
        assert payload["status"] == "not_configured"


def test_async_provider_is_awaited():
    async def provider(name):
        return {"source": "binance_usdm_public", "endpoint": name}

    response = TestClient(create_app(provider)).get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["endpoint"] == "health"


def test_private_account_endpoints_require_configured_bearer_token():
    calls = []

    def provider(name):
        calls.append(name)
        return {"source": "binance_usdm_demo", "status": "partial"}

    client = TestClient(
        create_app(provider, private_read_required=True, private_read_token="local-read-token")
    )
    assert client.get("/api/v1/account").status_code == 401
    assert client.get(
        "/api/v1/account", headers={"Authorization": "Bearer wrong-token"}
    ).status_code == 401
    response = client.get(
        "/api/v1/account", headers={"Authorization": "Bearer local-read-token"}
    )
    assert response.status_code == 200
    assert calls == ["account"]


def test_private_account_endpoints_fail_closed_without_auth_secret():
    client = TestClient(create_app(private_read_required=True))
    response = client.get("/api/v1/account")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "private_read_auth_not_configured"


def test_private_read_auth_tracks_changes_after_startup():
    enabled = False
    client = TestClient(
        create_app(
            private_read_required=lambda: enabled,
            private_read_token="local-read-token",
        )
    )
    assert client.get("/api/v1/account").status_code == 200
    enabled = True
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/account").status_code == 401
    assert client.get("/orders").status_code == 401
    assert client.get(
        "/api/v1/account", headers={"Authorization": "Bearer local-read-token"}
    ).status_code == 200
    enabled = False
    assert client.get("/account").status_code == 200


def test_openapi_operation_ids_are_unique_without_warnings():
    app = create_app()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        schema = app.openapi()

    operation_ids = [
        operation["operationId"]
        for path in schema["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert len(operation_ids) == len(set(operation_ids))
    settings = schema["paths"]["/api/v1/settings/demo"]
    assert settings["get"]["operationId"] != settings["post"]["operationId"]
