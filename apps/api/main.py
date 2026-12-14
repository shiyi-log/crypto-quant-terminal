"""Read-only API boundary for the new trading system.

The application deliberately has no default market or account data. A caller
may inject a synchronous ``provider(name) -> dict`` function. Provider output
is encoded without importing storage, exchange adapters, or the legacy app.
"""

from __future__ import annotations

import inspect
import hmac
import os
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .market_provider import PublicMarketProvider
from .runtime_provider import RuntimeReadinessProvider

Provider = Callable[[str], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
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
_PRIVATE_ENDPOINTS = {"account", "portfolio", "risk", "orders", "fills", "fees", "reconciliation"}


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
    private_read_required: bool = False,
    private_read_token: str | None = None,
) -> FastAPI:
    """Build an API app around an explicit read-only provider."""
    app = FastAPI(title="Quant Terminal API", version="0.0.1")

    for name in _ENDPOINTS:
        path = f"/api/v1/{name}"

        async def handler(request: Request, name: str = name):
            if private_read_required and name in _PRIVATE_ENDPOINTS:
                if not private_read_token:
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "private_read_auth_not_configured"},
                    )
                authorization = request.headers.get("authorization", "")
                supplied_token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
                if not supplied_token or not hmac.compare_digest(supplied_token, private_read_token):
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
            return JSONResponse(content=_encode(payload))

        app.add_api_route(path, handler, methods=["GET"], name=f"get_{name}_v1")
        app.add_api_route(f"/{name}", handler, methods=["GET"], name=f"get_{name}")
    return app


# The importable production app combines public market observations with
# explicit local runtime readiness. Private account views require a bearer
# token whenever private account reads are enabled in the local config.
_runtime_provider = RuntimeReadinessProvider(market=PublicMarketProvider())
app = create_app(
    _runtime_provider,
    private_read_required=bool(_runtime_provider.config and _runtime_provider.config.demo.account_read_enabled),
    private_read_token=os.environ.get("QUANT_API_READ_TOKEN"),
)
