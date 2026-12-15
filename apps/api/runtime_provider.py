"""Read-only runtime status provider for the dashboard.

The public market provider owns market observations.  This adapter adds the
local runtime readiness state without inventing account, order, fill, or
performance records.  It is deliberately fail closed.  A configured service
can report its own state through ``service_state`` while unconfigured services
remain explicitly unavailable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
import os
from uuid import uuid4
from pathlib import Path
from typing import Any

from apps.config import DemoConfig, RuntimeConfig, load_config
from apps.supervisor.main import build_status
from packages.execution import BinanceDemoExecutionPort, DEMO_BASE_URL

from .market_provider import PublicMarketProvider
from packages.exchange.binance_account import (
    BinanceAccountClient,
    BinanceAccountCredentials,
    BinanceRequestError,
)
from .demo_credentials import DemoCredentialStore, DemoCredentialStoreError, DemoCredentials


ServiceState = Callable[[], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


def _common(source: str = "runtime_config") -> dict[str, Any]:
    return {"source": source, "read_only": True, "as_of_ms": None}


def _configured_or_disabled(config: RuntimeConfig, service: str) -> dict[str, Any]:
    status = build_status(config)
    return dict(status["services"][service])


@dataclass(slots=True)
class RuntimeReadinessProvider:
    """Compose market data and local service readiness into one API provider."""

    market: PublicMarketProvider | None = None
    config: RuntimeConfig | None = None
    config_path: str | Path | None = None
    service_states: Mapping[str, ServiceState] | None = None
    credential_store: DemoCredentialStore | None = None
    _demo_credentials: DemoCredentials | None = None
    _demo_account_read_enabled: bool = False
    _settings_revision: str = field(default_factory=lambda: uuid4().hex, init=False)
    demo_execution_port: BinanceDemoExecutionPort = field(
        default_factory=BinanceDemoExecutionPort, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self.market = self.market or PublicMarketProvider()
        self.config = self.config or load_config(self.config_path)
        self.service_states = self.service_states or {}
        self.credential_store = self.credential_store or DemoCredentialStore()
        try:
            self._demo_credentials = self.credential_store.load()
        except DemoCredentialStoreError:
            self._demo_credentials = None
        saved_credentials = self._demo_credentials
        if saved_credentials is None:
            env_key = os.environ.get("BINANCE_DEMO_API_KEY", "").strip()
            env_secret = os.environ.get("BINANCE_DEMO_API_SECRET", "").strip()
            if env_key and env_secret:
                self._demo_credentials = DemoCredentials(env_key, env_secret)
        try:
            stored_read_enabled = self.credential_store.load_account_read_enabled()
        except DemoCredentialStoreError:
            stored_read_enabled = None
        configured_read_enabled = (
            self.config.demo.account_read_enabled
            if stored_read_enabled is None
            else stored_read_enabled
        )
        read = bool(configured_read_enabled and self._demo_credentials)
        submit = False
        if read and stored_read_enabled is True and saved_credentials:
            try:
                submit = self.credential_store.submission_enabled(saved_credentials)
            except DemoCredentialStoreError:
                pass  # An unreadable grant must never enable the order adapter.
        self._apply_demo_settings(read, submit)

    def _check_demo_permission(self) -> bool:
        """Recheck the local grant before dispatch, including changes by other processes."""
        assert self.credential_store is not None
        if not self.demo_execution_port.enabled:
            return False
        try:
            credentials = self.credential_store.load()
            if (
                credentials is not None
                and credentials == self._demo_credentials
                and self.credential_store.load_account_read_enabled() is True
                and self.credential_store.submission_enabled(credentials)
            ):
                return True
        except DemoCredentialStoreError:
            pass
        self._apply_demo_settings(self._demo_account_read_enabled, False)
        return False

    def _apply_demo_settings(self, read: bool, submit: bool) -> None:
        """Configure only the Demo adapter. No scheduler or workflow is started."""
        assert self.config is not None
        credentials = self._demo_credentials
        if not submit or not read or credentials is None:
            self.demo_execution_port.enabled = False
            self.demo_execution_port = BinanceDemoExecutionPort()
        elif not self.demo_execution_port.enabled:
            self.demo_execution_port = BinanceDemoExecutionPort(
                credentials.api_key, credentials.api_secret, enabled=True,
                permission_check=self._check_demo_permission,
            )
        self._settings_revision = uuid4().hex
        self._demo_account_read_enabled = read
        self.config = replace(
            self.config,
            demo=DemoConfig(
                enabled=read,
                account_read_enabled=read,
                order_submission_enabled=self.demo_execution_port.enabled,
            ),
        )

    def demo_settings(self) -> dict[str, Any]:
        """Return non-secret Demo configuration for the settings screen."""
        assert self.credential_store is not None
        assert self.config is not None
        self._check_demo_permission()
        demo = _configured_or_disabled(self.config, "demo")
        try:
            status = self.credential_store.status()
        except DemoCredentialStoreError as exc:
            return {
                **_common("local_demo_settings"),
                "status": "unavailable",
                "configured": False,
                "api_key_masked": None,
                "storage": "unavailable",
                "enabled": False,
                "account_read_enabled": False,
                "order_submission_enabled": False,
                "execution_ready": False,
                "execution_blocker": exc.code,
                "endpoint": DEMO_BASE_URL,
                "reason": exc.code,
            }
        return {
            **_common("local_demo_settings"),
            "status": "configured" if status["configured"] else "not_configured",
            "configured": bool(status["configured"]),
            "api_key_masked": status["api_key_hint"],
            "storage": status["storage"],
            "enabled": self._demo_account_read_enabled,
            "account_read_enabled": self._demo_account_read_enabled,
            "order_submission_enabled": demo["order_submission_enabled"],
            "settings_revision": self._settings_revision,
            "execution_ready": demo["execution_ready"],
            "execution_blocker": demo["reason"],
            "endpoint": DEMO_BASE_URL,
        }

    def configure_demo_settings(
        self,
        *,
        api_key: str = "",
        api_secret: str = "",
        enabled: bool = True,
        account_read_enabled: bool = True,
        order_submission_enabled: bool = False,
    ) -> dict[str, Any]:
        """Require a separate local opt-in for the previously saved Demo account."""
        flags = (enabled, account_read_enabled, order_submission_enabled)
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("demo_settings_boolean_fields_required")
        api_key = api_key.strip()
        api_secret = api_secret.strip()
        assert self.credential_store is not None
        if bool(api_key) != bool(api_secret):
            raise ValueError("api_key_and_api_secret_must_be_provided_together")
        if order_submission_enabled:
            if (
                api_key or not enabled or not account_read_enabled
                or not self._demo_account_read_enabled
                or self._demo_credentials is None
                or self.credential_store.load() != self._demo_credentials
                or self.credential_store.load_account_read_enabled() is not True
            ):
                raise ValueError("demo_submission_requires_saved_account_read")
            self.credential_store.save_submission_permission(self._demo_credentials)
            self._apply_demo_settings(True, True)
            return self.demo_settings()
        if account_read_enabled and not api_key and self._demo_credentials is None:
            raise ValueError("api_key_and_api_secret_required")
        # Revoke before rotating credentials or changing the account read switch.
        self._apply_demo_settings(self._demo_account_read_enabled, False)
        self.credential_store.save_submission_permission(None)
        if api_key and api_secret:
            self.credential_store.save(api_key, api_secret)
            self._demo_credentials = DemoCredentials(api_key, api_secret)
        effective_enabled = bool(enabled and account_read_enabled and self._demo_credentials)
        self.credential_store.save_account_read_enabled(effective_enabled)
        self._apply_demo_settings(effective_enabled, False)
        return self.demo_settings()

    async def test_demo_connection(self, *, api_key: str, api_secret: str) -> dict[str, Any]:
        """Validate Demo read credentials without saving or returning them."""
        api_key = api_key.strip()
        api_secret = api_secret.strip()
        if not api_key or not api_secret:
            raise ValueError("api_key_and_api_secret_required")
        client = BinanceAccountClient(
            BinanceAccountCredentials(api_key=api_key, api_secret=api_secret),
            enabled=True,
        )
        try:
            await client.account()
        except BinanceRequestError as exc:
            return {
                **_common("binance_usdm_demo"),
                "status": "unavailable",
                "connected": False,
                "account_readable": False,
                "reason": "demo_connection_rejected",
                "error_status": exc.status,
            }
        except Exception:
            return {
                **_common("binance_usdm_demo"),
                "status": "unavailable",
                "connected": False,
                "account_readable": False,
                "reason": "demo_connection_failed",
            }
        finally:
            await client.close()
        return {
            **_common("binance_usdm_demo"),
            "status": "ok",
            "connected": True,
            "account_readable": True,
            "history_reconciliation_safe": False,
            "reason": "account_endpoint_verified_history_not_checked",
        }

    def clear_demo_settings(self) -> dict[str, Any]:
        assert self.credential_store is not None
        self._apply_demo_settings(False, False)
        self.credential_store.delete()
        self._demo_credentials = None
        return self.demo_settings()

    async def handle_demo_settings(
        self, action: str, payload: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        """Serve the local settings page contract without exposing secrets."""
        if action == "get":
            return self.demo_settings()
        values = dict(payload or {})
        if action == "test":
            api_key = str(values.get("api_key", "")).strip()
            api_secret = str(values.get("api_secret", ""))
            if not api_key and not api_secret and self._demo_credentials is not None:
                api_key = self._demo_credentials.api_key
                api_secret = self._demo_credentials.api_secret
            return await self.test_demo_connection(
                api_key=api_key,
                api_secret=api_secret,
            )
        if action != "save":
            raise ValueError("unsupported_demo_settings_action")
        if values.get("order_submission_enabled") is True:
            self._check_demo_permission()
            if values.get("settings_revision") != self._settings_revision:
                raise ValueError("demo_settings_changed_reload_required")
        return self.configure_demo_settings(
            api_key=str(values.get("api_key", "")),
            api_secret=str(values.get("api_secret", "")),
            enabled=values.get("enabled"),
            account_read_enabled=values.get("account_read_enabled"),
            order_submission_enabled=values.get("order_submission_enabled"),
        )

    async def _service(self, name: str) -> dict[str, Any] | None:
        callback = self.service_states.get(name)
        if callback is None:
            return None
        result = callback()
        if hasattr(result, "__await__"):
            result = await result
        if not isinstance(result, Mapping):
            return {
                **_common("runtime_service"),
                "status": "unknown",
                "reason": f"{name}_provider_contract_invalid",
            }
        return dict(result)

    async def _health(self) -> dict[str, Any]:
        assert self.market is not None
        assert self.config is not None
        market = dict(await self.market("health"))
        self._check_demo_permission()
        status = build_status(self.config)
        runtime = {
            "status": status["status"],
            "connected": status["connected"],
            "can_trade": status["can_trade"],
            "blockers": list(status["blockers"]),
            "services": status["services"],
        }
        # A public market outage is the most useful top-level state for the
        # dashboard.  Runtime blockers remain visible under ``runtime``.
        if market.get("status") == "unavailable":
            overall = "unavailable"
        elif status["blockers"]:
            overall = "degraded"
        else:
            overall = str(market.get("status", "unknown"))
        market["status"] = overall
        market["runtime"] = runtime
        market["config_source"] = self.config.source
        return market

    async def _demo_account(self) -> dict[str, Any]:
        """Read a Demo snapshot only after the account-read switch is enabled."""
        assert self.config is not None
        if not self._demo_account_read_enabled or self._demo_credentials is None:
            return {
                **_common(),
                "status": "disabled",
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "reason": "demo_account_read_disabled",
            }

        api_key = self._demo_credentials.api_key if self._demo_credentials else os.environ.get("BINANCE_DEMO_API_KEY", "")
        api_secret = self._demo_credentials.api_secret if self._demo_credentials else os.environ.get("BINANCE_DEMO_API_SECRET", "")
        if not api_key.strip() or not api_secret.strip():
            return {
                **_common(),
                "status": "blocked",
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "reason": "demo_credentials_missing",
            }

        client = BinanceAccountClient(
            BinanceAccountCredentials(api_key=api_key, api_secret=api_secret),
            enabled=True,
        )
        try:
            snapshot = await client.snapshot()
        except Exception as exc:
            return {
                **_common("binance_usdm_demo"),
                "status": "unavailable",
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "reason": "demo_account_read_failed",
                "error_status": exc.status if isinstance(exc, BinanceRequestError) else None,
            }
        finally:
            await client.close()

        positions = [
            {
                "symbol": position.symbol,
                "side": "long" if position.position_amount > 0 else "short",
                "quantity": abs(position.position_amount),
                "entry_price": position.entry_price,
                "mark_price": position.mark_price,
                "unrealized_pnl": position.unrealized_pnl,
                "leverage": position.leverage,
                "isolated": position.isolated,
            }
            for position in snapshot.positions
            if position.position_amount != 0
        ]
        equity = snapshot.wallet_balance + snapshot.total_unrealized_pnl
        return {
            **_common("binance_usdm_demo"),
            "as_of_ms": snapshot.fetched_at_ms,
            "status": "partial",
            "account_id": "binance_usdm_demo",
            "equity": equity,
            "day_start_equity": None,
            "peak_equity": None,
            "available_balance": snapshot.available_balance,
            "currency": "USDT",
            "margin_mode": (
                "isolated"
                if positions and all(item["isolated"] is True for item in positions)
                else None
            ),
            "positions": positions,
            "open_orders": [
                {
                    "symbol": order.symbol,
                    "order_id": order.order_id,
                    "client_order_id": order.client_order_id,
                    "status": order.status,
                    "side": order.side,
                    "type": order.order_type,
                    "quantity": order.orig_qty,
                    "executed_quantity": order.executed_qty,
                    "average_price": order.avg_price,
                    "reduce_only": order.reduce_only,
                    "updated_at_ms": order.update_time_ms,
                }
                for order in snapshot.open_orders
            ],
            "fills": [
                {
                    "symbol": fill.symbol,
                    "trade_id": fill.trade_id,
                    "order_id": fill.order_id,
                    "side": fill.side,
                    "price": fill.price,
                    "quantity": fill.quantity,
                    "fee": fill.commission,
                    "fee_asset": fill.commission_asset,
                    "realized_pnl": fill.realized_pnl,
                    "occurred_at_ms": fill.time_ms,
                }
                for fill in snapshot.fills
            ],
            "income": [
                {
                    "symbol": income.symbol,
                    "type": income.income_type,
                    "amount": income.income,
                    "asset": income.asset,
                    "occurred_at_ms": income.time_ms,
                    "transaction_id": income.transaction_id,
                }
                for income in snapshot.income
            ],
            "fill_query_symbols": list(snapshot.fill_symbols),
            "fill_query_scope": "requested_symbols_open_orders_and_nonzero_positions",
            "income_history_limit": 1000,
            "fills_truncated": snapshot.fills_truncated,
            "income_truncated": snapshot.income_truncated,
            "history_page_truncated": snapshot.fills_truncated or snapshot.income_truncated,
            "history_reconciliation_safe": False,
            "account_reconciliation_complete": False,
            "reason": (
                "account_history_truncated"
                if snapshot.fills_truncated or snapshot.income_truncated
                else "day_start_and_peak_equity_not_persisted"
            ),
        }

    async def __call__(self, name: str) -> Mapping[str, Any]:
        assert self.config is not None
        assert self.market is not None

        if name == "health":
            return await self._health()
        if name in {"universe", "signals"}:
            return await self.market(name)
        if name in {"account", "portfolio"}:
            supplied = await self._service(name)
            if supplied is not None:
                return supplied
            if name == "account" and self.config.demo.account_read_enabled:
                return await self._demo_account()
            return {
                **_common(),
                "status": "unknown",
                "reason": "account_provider_not_configured",
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "long_notional": None,
                "short_notional": None,
                "gross_notional": None,
                "targets": [],
            }
        if name == "risk":
            supplied = await self._service(name)
            if supplied is not None:
                return supplied
            return {
                **_common(),
                "status": "reduce_only",
                "mode": "reduce_only",
                "allow_increase": False,
                "reasons": ["account_equity_unknown", "account_reconciliation_unknown"],
                "daily_loss": None,
                "drawdown": None,
                "cancel_opening_orders": True,
                "maintain_protection": True,
            }

        supplied = await self._service(name)
        if supplied is not None:
            return supplied

        if name == "strategies":
            strategy = self.config.strategy
            return {
                **_common(),
                "status": "configured_not_running",
                "items": [
                    {
                        "id": "cross_sectional_momentum_v1",
                        "state": "configured_not_running",
                        "rebalance_interval_minutes": strategy.rebalance_interval_minutes,
                        "universe_size": strategy.universe_size,
                        "long_target_count": strategy.long_target_count,
                        "short_target_count": strategy.short_target_count,
                        "momentum_timeframes": list(strategy.momentum_timeframes),
                    }
                ],
                "reason": "strategy_scheduler_not_started",
            }
        if name == "runs":
            return {
                **_common(),
                "status": "not_started",
                "items": [],
                "reason": "strategy_scheduler_not_started",
            }
        if name == "modes":
            self._check_demo_permission()
            demo = _configured_or_disabled(self.config, "demo")
            return {
                **_common(),
                "status": "ready_read_only",
                "items": [
                    {
                        "mode": "paper",
                        "enabled": self.config.paper.enabled,
                        "state": "disabled" if not self.config.paper.enabled else "blocked",
                        "orders_sent": False,
                    },
                    {
                        "mode": "demo",
                        "enabled": self.config.demo.enabled,
                        "state": "disabled" if not self.config.demo.enabled else "blocked",
                        "account_read_enabled": self.config.demo.account_read_enabled,
                        "order_submission_enabled": demo["order_submission_enabled"],
                        "execution_ready": demo["execution_ready"],
                        "execution_blocker": demo["reason"],
                        "orders_sent": False,
                    },
                    {"mode": "live", "enabled": False, "state": "disabled", "orders_sent": False},
                ],
            }
        return {
            **_common(),
            "status": "not_configured",
            "items": [],
            "reason": "account_provider_not_configured",
        }


__all__ = ["RuntimeReadinessProvider", "ServiceState"]
