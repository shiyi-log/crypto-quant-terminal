"""Local dry-run entry points backed by real public market observations."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

from apps.config import RuntimeConfig
from apps.orchestrator.service import (
    CollectorMarketSource,
    OrchestratorMode,
    SQLiteOrchestratorStore,
    StrategyOrchestrator,
)
from packages.domain import Account, RiskInputs


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def _result_payload(result) -> dict[str, Any]:
    portfolio = result.portfolio
    return {
        "cycle_id": result.cycle_id,
        "mode": result.mode.value,
        "status": result.status,
        "as_of_ms": result.as_of_ms,
        "account_basis": "configured_reference_equity" if result.mode is OrchestratorMode.DRY_RUN else "exchange_account",
        "orders_sent": bool(result.order_ids),
        "can_increase": result.can_increase,
        "reasons": list(result.reasons),
        "signals": [
            {"symbol": item.symbol, "side": item.side, "score": item.score, "rank": item.rank}
            for item in result.signals
        ],
        "portfolio": None if portfolio is None else {
            "equity": portfolio.equity,
            "long_notional": portfolio.long_notional,
            "short_notional": portfolio.short_notional,
            "gross_notional": portfolio.gross_notional,
            "targets": [
                {
                    "symbol": item.symbol,
                    "side": item.side,
                    "quantity": item.quantity,
                    "price": item.price,
                    "notional": item.notional,
                }
                for item in portfolio.targets
            ],
        },
        "risk_mode": result.risk_mode,
        "order_ids": list(result.order_ids),
        "quarantined_order_ids": list(result.quarantined_order_ids),
        "checkpoint_version": result.checkpoint_version,
    }


def build_dry_run_orchestrator(config: RuntimeConfig) -> tuple[StrategyOrchestrator, SQLiteOrchestratorStore]:
    """Build a non-trading strategy preview using only configured reference equity."""
    interval_seconds = config.strategy.rebalance_interval_minutes * 60
    store = SQLiteOrchestratorStore("data/orchestrator.sqlite3", namespace="dry_run")
    reference_equity = config.risk.reference_equity_usdt

    def reference_account() -> Account:
        return Account(
            account_id=None,
            positions=(),
            equity=reference_equity,
            day_start_equity=reference_equity,
            peak_equity=reference_equity,
            currency="USDT",
            margin_mode="isolated",
        )

    def simulation_checks() -> RiskInputs:
        # The dry-run reference portfolio has no venue account, orders, or fills.
        # These checks validate only the signal and target calculation path.
        return RiskInputs(
            data_fresh=True,
            data_complete=True,
            ledger_reconciled=True,
            orders_reconciled=True,
            balances_reconciled=True,
            positions_reconciled=True,
            protection_known=True,
            market_connected=True,
            exchange_connected=True,
        )

    orchestrator = StrategyOrchestrator(
        market_source=CollectorMarketSource(),
        account_source=reference_account,
        checks_source=simulation_checks,
        ledger=store,
        checkpoint=store,
        mode=OrchestratorMode.DRY_RUN,
        interval_seconds=interval_seconds,
    )
    return orchestrator, store


async def run_dry_cycle(config: RuntimeConfig) -> tuple[dict[str, Any], int]:
    orchestrator, store = build_dry_run_orchestrator(config)
    try:
        result = await orchestrator.run_once()
        return _json_value(_result_payload(result)), 0 if result.status == "completed" else 2
    finally:
        store.close()


async def run_dry_scheduler(config: RuntimeConfig) -> int:
    orchestrator, store = build_dry_run_orchestrator(config)
    try:
        while True:
            result = await orchestrator.run_once()
            print(json.dumps(_json_value(_result_payload(result)), ensure_ascii=False), flush=True)
            await asyncio.sleep(orchestrator.interval_seconds)
    except asyncio.CancelledError:
        return 0
    finally:
        store.close()


__all__ = ["build_dry_run_orchestrator", "run_dry_cycle", "run_dry_scheduler"]
