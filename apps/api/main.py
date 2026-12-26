"""Read-only API boundary for the new trading system.

The application deliberately has no default market or account data. A caller
may inject a synchronous ``provider(name) -> dict`` function. Provider output
is encoded without importing storage, exchange adapters, or the legacy app.
"""

from __future__ import annotations

import inspect
import hmac
import ipaddress
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from apps.local_read import PRIVATE_ENDPOINTS, read_token

from .market_provider import PublicMarketProvider
from .runtime_provider import RuntimeReadinessProvider

Provider = Callable[[str], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
DemoSettingsHandler = Callable[
    [str, Mapping[str, Any] | None], Mapping[str, Any] | Awaitable[Mapping[str, Any]]
]
_ENDPOINTS = (
    "health",
    "account",
    "universe",
    "signals",
    "portfolio",
    "risk",
    "orders",
    "fills",
    "fees",
    "reconciliation",
    "strategies",
    "runs",
    "modes",
)


def _encode(value: Any) -> Any:
    """Convert transport values while preserving Decimal precision as strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_encode(item) for item in value]
    if hasattr(value, "model_dump"):
        return _encode(value.model_dump(mode="python"))
    return value


def _default_payload(name: str) -> dict[str, Any]:
    common = {"source": "unknown", "read_only": True, "as_of_ms": None}
    if name == "health":
        return {
            **common,
            "status": "not_configured",
            "connected": False,
            "provider_configured": False,
        }
    if name == "account":
        return {
            **common,
            "account_id": None,
            "equity": None,
            "day_start_equity": None,
            "peak_equity": None,
            "currency": "USDT",
            "margin_mode": None,
            "positions": None,
        }
    if name in ("universe", "signals"):
        return {**common, "items": []}
    if name == "portfolio":
        return {
            **common,
            "equity": None,
            "long_notional": None,
            "short_notional": None,
            "gross_notional": None,
            "targets": [],
        }
    if name == "risk":
        return {
            **common,
            "mode": "reduce_only",
            "allow_increase": False,
            "reasons": ["provider_not_configured"],
            "daily_loss": None,
            "drawdown": None,
            "cancel_opening_orders": True,
            "maintain_protection": True,
        }
    if name in {"orders", "fills", "fees", "reconciliation", "strategies", "runs", "modes"}:
        return {
            **common,
            "items": [],
            "status": "not_configured",
            "reason": "account_provider_not_configured",
        }
    raise KeyError(name)


def create_app(
    provider: Provider | None = None,
    *,
    private_read_required: bool | Callable[[], bool] = False,
    private_read_token: str | None = None,
    demo_settings_handler: DemoSettingsHandler | None = None,
) -> FastAPI:
    """Build an API app around an explicit read-only provider."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            if isinstance(provider, RuntimeReadinessProvider):
                provider.start()
            yield
        finally:
            if isinstance(provider, RuntimeReadinessProvider):
                provider.close()
            market = provider.market if isinstance(provider, RuntimeReadinessProvider) else provider
            if isinstance(market, PublicMarketProvider):
                await market.aclose()

    app = FastAPI(title="Quant Terminal API", version="0.3.1", lifespan=lifespan)

    def register_endpoint(name: str) -> None:
        # Bind the resource to the route. FastAPI interprets a defaulted
        # handler argument as an overridable query parameter.
        async def handler(request: Request):
            started = time.perf_counter() if name == "health" else None
            needs_auth = private_read_required() if callable(private_read_required) else private_read_required
            if needs_auth and name in PRIVATE_ENDPOINTS:
                if not private_read_token:
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "private_read_auth_not_configured"},
                    )
                headers = request.headers.getlist("authorization")
                authorization = headers[0] if len(headers) == 1 else ""
                supplied_token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
                if not supplied_token or not supplied_token.isascii() or not hmac.compare_digest(supplied_token, private_read_token):
                    raise HTTPException(
                        status_code=401,
                        detail={"code": "private_read_unauthorized"},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            if provider is None:
                payload = _default_payload(name)
            else:
                try:
                    payload = provider(name)
                    if inspect.isawaitable(payload):
                        payload = await payload
                except Exception as exc:
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "provider_unavailable", "endpoint": name},
                    ) from exc
                if not isinstance(payload, Mapping):
                    raise HTTPException(
                        status_code=500,
                        detail={"code": "provider_contract_invalid", "endpoint": name},
                    )
            response = JSONResponse(content=_encode(payload))
            if name in PRIVATE_ENDPOINTS:
                response.headers["Cache-Control"] = "no-store"
            if started is not None:
                duration_ms = (time.perf_counter() - started) * 1000
                response.headers["Server-Timing"] = f"health;dur={duration_ms:.3f}"
            return response

        app.add_api_route(f"/api/v1/{name}", handler, methods=["GET"], name=f"get_{name}_v1")
        app.add_api_route(f"/{name}", handler, methods=["GET"], name=f"get_{name}")

    for name in _ENDPOINTS:
        register_endpoint(name)

    async def demo_settings(request: Request):
        if demo_settings_handler is None:
            raise HTTPException(status_code=503, detail={"code": "demo_settings_not_configured"})
        client_host = request.client.host if request.client is not None else ""
        try:
            client_is_local = ipaddress.ip_address(client_host).is_loopback
        except ValueError:
            client_is_local = client_host == "testclient"
        origin = request.headers.get("origin")
        if origin:
            parsed_origin = urlsplit(origin)
            origin_host = parsed_origin.hostname or ""
            try:
                origin_is_local = ipaddress.ip_address(origin_host).is_loopback
            except ValueError:
                origin_is_local = origin_host.lower() == "localhost"
            if parsed_origin.scheme not in {"http", "https"} or not origin_is_local:
                raise HTTPException(status_code=403, detail={"code": "local_origin_required"})
        if not client_is_local:
            raise HTTPException(status_code=403, detail={"code": "loopback_client_required"})
        payload: Mapping[str, Any] | None = None
        action = "get"
        if request.method == "POST":
            action = "test" if request.url.path.endswith("/test") else "save"
            try:
                body = await request.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail={"code": "invalid_json"}) from exc
            if not isinstance(body, Mapping):
                raise HTTPException(status_code=422, detail={"code": "settings_payload_must_be_object"})
            payload = body
        try:
            result = demo_settings_handler(action, payload)
            if inspect.isawaitable(result):
                result = await result
        except ValueError as exc:
            # Values are intentionally reduced to stable error codes so a
            # malformed request can never echo a credential into the response.
            raise HTTPException(status_code=422, detail={"code": str(exc)}) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail={"code": "demo_settings_unavailable"}) from exc
        if not isinstance(result, Mapping):
            raise HTTPException(status_code=500, detail={"code": "demo_settings_contract_invalid"})
        return JSONResponse(content=_encode(result))

    # Register each method separately. FastAPI assigns one operation ID per
    # route, so combining GET and POST would make both methods share an ID.
    app.add_api_route(
        "/api/v1/settings/demo",
        demo_settings,
        methods=["GET"],
        name="demo_settings_v1_get",
        operation_id="demo_settings_v1_api_v1_settings_demo_get",
    )
    app.add_api_route(
        "/api/v1/settings/demo",
        demo_settings,
        methods=["POST"],
        name="demo_settings_v1_post",
        operation_id="demo_settings_v1_api_v1_settings_demo_post",
    )
    app.add_api_route(
        "/settings/demo",
        demo_settings,
        methods=["GET"],
        name="demo_settings_get",
        operation_id="demo_settings_settings_demo_get",
    )
    app.add_api_route(
        "/settings/demo",
        demo_settings,
        methods=["POST"],
        name="demo_settings_post",
        operation_id="demo_settings_settings_demo_post",
    )
    app.add_api_route(
        "/api/v1/settings/demo/test",
        demo_settings,
        methods=["POST"],
        name="test_demo_settings_v1",
        operation_id="test_demo_settings_v1_api_v1_settings_demo_test_post",
    )
    app.add_api_route(
        "/settings/demo/test",
        demo_settings,
        methods=["POST"],
        name="test_demo_settings",
        operation_id="test_demo_settings_settings_demo_test_post",
    )
    return app


# The importable production app combines public market observations with
# explicit local runtime readiness. Private account views require a bearer
# token whenever private account reads are enabled in the local config.
_runtime_provider = RuntimeReadinessProvider(market=PublicMarketProvider())
app = create_app(
    _runtime_provider,
    private_read_required=lambda: bool(
        _runtime_provider.config and _runtime_provider.config.demo.account_read_enabled
    ),
    private_read_token=read_token(),
    demo_settings_handler=_runtime_provider.handle_demo_settings,
)
