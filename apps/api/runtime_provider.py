"""Read-only runtime status provider for the dashboard.

The public market provider owns market observations.  This adapter adds the
local runtime readiness state without inventing account, order, fill, or
performance records.  It is deliberately fail closed.  A configured service
can report its own state through ``service_state`` while unconfigured services
remain explicitly unavailable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from apps.config import RuntimeConfig, load_config
from apps.supervisor.main import build_status

from .market_provider import PublicMarketProvider
from packages.exchange.binance_account import (
    BinanceAccountClient,
    BinanceAccountCredentials,
    BinanceRequestError,
)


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

    def __post_init__(self) -> None:
        self.market = self.market or PublicMarketProvider()
        self.config = self.config or load_config(self.config_path)
        self.service_states = self.service_states or {}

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
        if not self.config.demo.enabled or not self.config.demo.account_read_enabled:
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

        api_key = os.environ.get("BINANCE_DEMO_API_KEY", "")
        api_secret = os.environ.get("BINANCE_DEMO_API_SECRET", "")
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
                        "order_submission_enabled": False,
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
