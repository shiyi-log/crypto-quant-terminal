from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest

from apps.orchestrator import (
    MarketCycle,
    MemoryCheckpointStore,
    OrchestratorMode,
    SQLiteOrchestratorStore,
    StrategyOrchestrator,
)
from apps.execution.service import ExecutionService, SQLiteWorkflowStore
from packages.domain import Account, Portfolio, Position, RiskInputs, SymbolObservation, Target
from packages.execution import DispatchResult, ObservationStatus, OrderObservation, SubmitLimit


def _observation(symbol: str, score: str = "1") -> SymbolObservation:
    return SymbolObservation(
        symbol=symbol,
        as_of_ms=7_776_000_000,
        listed_at_ms=0,
        price=Decimal("10"),
        volume_24h_usdt=Decimal("1000000"),
        returns_by_timeframe={"15m": Decimal(score), "1h": Decimal(score), "4h": Decimal(score), "1d": Decimal(score)},
        vol_by_timeframe={"15m": Decimal("0.1"), "1h": Decimal("0.1"), "4h": Decimal("0.1"), "1d": Decimal("0.1")},
        quantity_step=Decimal("0.1"),
        min_quantity=Decimal("0.1"),
        min_notional=Decimal("1"),
        tick_size=Decimal("0.1"),
    )


class FakeMarket:
    def __init__(self, *, connected: bool = True, fresh: bool = True) -> None:
        self.cycle = MarketCycle(
            observations=tuple(_observation(f"COIN{i}USDT", str(20 - i) if i < 10 else str(i - 19)) for i in range(20)),
            as_of_ms=7_776_000_000,
            fresh=fresh,
            complete=fresh,
            connected=connected,
            source="test",
        )

    async def collect(self) -> MarketCycle:
        return self.cycle


class HealthyAccount:
    def __call__(self) -> Account:
        return Account(
            positions=(),
            equity=Decimal("1000"),
            day_start_equity=Decimal("1000"),
            peak_equity=Decimal("1000"),
            currency="USDT",
        )


class HealthyChecks:
    def __call__(self) -> RiskInputs:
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


def test_unavailable_market_blocks_and_checkpoints() -> None:
    store = MemoryCheckpointStore()
    market = FakeMarket(connected=False, fresh=False)
    orchestrator = StrategyOrchestrator(market, checkpoint=store)
    result = asyncio.run(orchestrator.run_once())
    assert result.status == "blocked"
    assert "market_disconnected" in result.reasons
    assert store.load()["version"] == 1


def test_dry_run_generates_targets_without_orders() -> None:
    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        mode=OrchestratorMode.DRY_RUN,
    )
    result = asyncio.run(orchestrator.run_once())
    assert result.status == "completed"
    assert result.portfolio is not None
    assert result.portfolio.targets
    assert result.order_ids == ()
    assert result.can_increase is False


def test_sqlite_store_persists_cycle_events_and_checkpoint(tmp_path) -> None:
    path = tmp_path / "runtime.sqlite3"
    store = SQLiteOrchestratorStore(path, namespace="dry_run")
    orchestrator = StrategyOrchestrator(
        FakeMarket(connected=False, fresh=False),
        checkpoint=store,
        ledger=store,
    )

    result = asyncio.run(orchestrator.run_once())
    assert result.status == "blocked"
    assert store.load()["cycle_id"] == result.cycle_id
    assert len(store.events("orchestrator:dry_run")) == 1
    store.close()

    reopened = SQLiteOrchestratorStore(path, namespace="dry_run")
    assert reopened.load()["version"] == 1
    assert reopened.events("orchestrator:dry_run")[0].idempotency_key == result.cycle_id
    reopened.close()


def test_paper_mode_requires_explicit_execution_service() -> None:
    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        mode=OrchestratorMode.PAPER,
    )
    result = asyncio.run(orchestrator.run_once())
    assert result.status == "blocked"
    assert "execution_not_configured" in result.reasons


class RecordingExecutionPort:
    def __init__(self, first_status="submitted") -> None:
        self.first_status = first_status
        self.commands = []

    def dispatch(self, command):
        self.commands.append(command)
        status = self.first_status if len(self.commands) == 1 else "submitted"
        return DispatchResult(status, f"dispatch_{status}", type(command).__name__)

    def observe_order(self, **kwargs):
        return OrderObservation(
            status=ObservationStatus.OPEN,
            observed_at_ms=kwargs["observed_at_ms"],
            venue_order_id="venue-order",
        )


def test_dispatch_stops_after_first_unconfirmed_order(tmp_path) -> None:
    port = RecordingExecutionPort(first_status="unknown")
    execution = ExecutionService(
        port=port, execution_enabled=True, allow_increase=True,
        store=SQLiteWorkflowStore(tmp_path / "execution.sqlite3"),
    )
    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=execution,
        mode=OrchestratorMode.DEMO,
    )

    result = asyncio.run(orchestrator.run_once())

    assert len(port.commands) == 1
    assert result.status == "blocked"
    assert result.can_increase is False
    assert any(reason.startswith("execution_dispatch_unknown:") for reason in result.reasons)
    assert result.quarantined_order_ids == (port.commands[0].intent.client_order_id,)


def test_sub_tick_marks_produce_legal_limits_within_side_budgets(tmp_path) -> None:
    market = FakeMarket()
    market.cycle = replace(market.cycle, observations=tuple(
        item.model_copy(update={"price": Decimal("10.001"), "tick_size": Decimal("0.25")})
        for item in market.cycle.observations
    ))
    port = RecordingExecutionPort()
    store = SQLiteWorkflowStore(tmp_path / "execution.sqlite3")
    orchestrator = StrategyOrchestrator(
        market,
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=ExecutionService(
            port=port, execution_enabled=True, allow_increase=True, store=store,
        ),
        mode=OrchestratorMode.DEMO,
    )
    try:
        result = asyncio.run(orchestrator.run_once())
    finally:
        store.close()
    assert len(result.signals) == len(port.commands) == 20
    orders = [command.intent for command in port.commands]
    assert {(order.side, order.limit_price) for order in orders} == {
        ("BUY", Decimal("10")), ("SELL", Decimal("10.25"))
    }
    for side in ("BUY", "SELL"):
        side_orders = [order for order in orders if order.side == side]
        assert sum(order.quantity * order.limit_price for order in side_orders) <= Decimal("750")
        assert sum(order.quantity * Decimal("10.001") for order in side_orders) <= Decimal("750")


@pytest.mark.parametrize(
    ("tick_size", "reason"),
    [("0.25", "order_below_exchange_minimum"), ("11", "limit_price_below_tick")],
)
def test_buy_limit_must_remain_executable_after_rounding(tick_size, reason) -> None:
    market = FakeMarket()
    observation = market.cycle.observations[0].model_copy(update={
        "price": Decimal("10.001"),
        "min_notional": Decimal("10.001"),
        "tick_size": Decimal(tick_size),
    })
    portfolio = Portfolio(
        targets=(Target(
            symbol=observation.symbol, side="long", quantity=Decimal("1"), price=observation.price,
        ),),
        equity=Decimal("1000"),
    )
    with pytest.raises(ValueError, match=reason):
        StrategyOrchestrator(market)._order_deltas(
            portfolio=portfolio, positions=(), created_at_ms=100,
            market=replace(market.cycle, observations=(observation,)),
        )


def test_repeated_market_cycle_never_resubmits_same_targets(tmp_path) -> None:
    port = RecordingExecutionPort()
    execution = ExecutionService(
        port=port, execution_enabled=True, allow_increase=True,
        store=SQLiteWorkflowStore(tmp_path / "execution.sqlite3"),
    )
    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=execution,
        mode=OrchestratorMode.DEMO,
    )

    first = asyncio.run(orchestrator.run_once())
    sent = sum(isinstance(command, SubmitLimit) for command in port.commands)
    second = asyncio.run(orchestrator.run_once())

    assert sent > 0
    assert sum(isinstance(command, SubmitLimit) for command in port.commands) == sent
    assert first.can_increase is False
    assert second.status == "blocked"
    assert second.reasons == ("duplicate_market_cycle",)


def test_unknown_account_positions_block_execution(tmp_path) -> None:
    class UnknownPositions:
        def __call__(self) -> Account:
            return Account(
                positions=None,
                equity=Decimal("1000"),
                day_start_equity=Decimal("1000"),
                peak_equity=Decimal("1000"),
                currency="USDT",
            )

    port = RecordingExecutionPort()
    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=UnknownPositions(),
        checks_source=HealthyChecks(),
        execution=ExecutionService(
            port=port, execution_enabled=True, allow_increase=True,
            store=SQLiteWorkflowStore(tmp_path / "execution.sqlite3"),
        ),
        mode=OrchestratorMode.DEMO,
    )

    result = asyncio.run(orchestrator.run_once())

    assert result.status == "blocked"
    assert result.reasons == ("account_positions_unknown",)
    assert port.commands == []


def test_mixed_market_timestamps_block_before_signal_calculation() -> None:
    market = FakeMarket()
    market.cycle = MarketCycle(
        observations=(market.cycle.observations[0], _observation("ETHUSDT").model_copy(update={"as_of_ms": 7_776_000_001})),
        as_of_ms=7_776_000_000,
        fresh=True,
        complete=True,
        connected=True,
        source="test",
    )
    orchestrator = StrategyOrchestrator(
        market,
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
    )

    result = asyncio.run(orchestrator.run_once())

    assert result.status == "blocked"
    assert "market_observation_timestamps_mismatch" in result.reasons
    assert result.signals == ()


def test_position_reversal_closes_old_side_before_opening_new_side() -> None:
    market = FakeMarket().cycle
    orchestrator = StrategyOrchestrator(FakeMarket())
    portfolio = Portfolio(
        targets=(Target(symbol="COIN0USDT", side="short", quantity=Decimal("2"), price=Decimal("10")),),
        equity=Decimal("1000"),
        as_of_ms=market.as_of_ms,
    )
    old_position = Position(
        symbol="COIN0USDT",
        side="long",
        quantity=Decimal("1"),
        entry_price=Decimal("10"),
    )

    close_old_side = orchestrator._order_deltas(
        portfolio=portfolio,
        positions=(old_position,),
        market=market,
        created_at_ms=100,
    )
    open_new_side = orchestrator._order_deltas(
        portfolio=portfolio,
        positions=(),
        market=market,
        created_at_ms=200,
    )

    assert len(close_old_side) == 1
    assert close_old_side[0].side == "SELL"
    assert close_old_side[0].quantity == Decimal("1")
    assert close_old_side[0].reduce_only is True
    assert len(open_new_side) == 1
    assert open_new_side[0].side == "SELL"
    assert open_new_side[0].quantity == Decimal("2")
    assert open_new_side[0].reduce_only is False


def test_restarted_orchestrator_recovers_open_orders_and_blocks_rebalancing(tmp_path) -> None:
    path = tmp_path / "runtime.sqlite3"
    store = SQLiteOrchestratorStore(path, namespace="demo")
    checkpoint = store
    first_port = RecordingExecutionPort()
    execution_store = SQLiteWorkflowStore(tmp_path / "execution.sqlite3")
    first = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=ExecutionService(
            port=first_port,
            execution_enabled=True,
            allow_increase=True,
            store=execution_store,
        ),
        ledger=store,
        checkpoint=checkpoint,
        mode=OrchestratorMode.DEMO,
    )

    submitted = asyncio.run(first.run_once())
    assert submitted.order_ids
    store.close()
    execution_store.close()

    reopened_store = SQLiteOrchestratorStore(path, namespace="demo")
    reopened_execution_store = SQLiteWorkflowStore(tmp_path / "execution.sqlite3")
    recovery_port = RecordingExecutionPort()
    next_market = FakeMarket()
    next_market.cycle = MarketCycle(
        observations=tuple(
            item.model_copy(update={"as_of_ms": item.as_of_ms + 900_000})
            for item in next_market.cycle.observations
        ),
        as_of_ms=next_market.cycle.as_of_ms + 900_000,
        fresh=True,
        complete=True,
        connected=True,
        source="test",
    )
    restarted = StrategyOrchestrator(
        next_market,
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=ExecutionService(
            port=recovery_port,
            execution_enabled=True,
            allow_increase=True,
            store=reopened_execution_store,
        ),
        ledger=reopened_store,
        checkpoint=reopened_store,
        mode=OrchestratorMode.DEMO,
    )

    recovered = asyncio.run(restarted.run_once())

    assert recovered.status == "blocked"
    assert "open_order_workflows" in recovered.reasons
    assert sum(isinstance(command, SubmitLimit) for command in recovery_port.commands) == 0
    assert len(restarted.execution.workflows) == len(submitted.order_ids)
    reopened_execution_store.close()
    reopened_store.close()


def test_recovery_requires_explicit_execution_reconciliation_hook(tmp_path) -> None:
    """Risk booleans alone cannot clear a durable restart recovery gate."""
    checkpoint = MemoryCheckpointStore()
    checkpoint.save(
        {
            "version": 4,
            "cycle_id": "demo:7776000000:4",
            "as_of_ms": 7_775_100_000,
            "status": "dispatching",
            "order_ids": ["q-recovered"],
            "execution_recovery_required": True,
            "execution_recovery_ids": ["q-recovered"],
        }
    )

    class TerminalExecution:
        @property
        def workflows(self):
            from packages.execution import OrderIntent, OrderStatus, OrderWorkflow

            return (
                OrderWorkflow(
                    OrderIntent(
                        client_order_id="q-recovered",
                        symbol="COIN0USDT",
                        side="BUY",
                        quantity=Decimal("1"),
                        quantity_step=Decimal("0.1"),
                        limit_price=Decimal("10"),
                        created_at_ms=1,
                        timeout_at_ms=2,
                        reduce_only=False,
                        strategy_id="test",
                    ),
                    status=OrderStatus.FILLED,
                ),
            )

    orchestrator = StrategyOrchestrator(
        FakeMarket(),
        account_source=HealthyAccount(),
        checks_source=HealthyChecks(),
        execution=TerminalExecution(),
        checkpoint=checkpoint,
        mode=OrchestratorMode.DEMO,
    )

    result = asyncio.run(orchestrator.run_once())

    assert result.status == "blocked"
    assert "execution_reconciliation_not_configured" in result.reasons


@pytest.mark.parametrize("now, status, expected", [
    (899, "completed", 6), (900, "completed", 5), (902, "completed", 3),
    (904.5, "completed", 0.5), (905, "completed", 900),
    (899, "blocked", 5), (902, "blocked", 3),
])
def test_scheduler_aligns_to_next_close_plus_five_seconds(now, status, expected):
    from apps.orchestrator.runtime import schedule

    delays = []

    async def action():
        return {"status": status}

    async def wait(seconds):
        delays.append(seconds)
        raise asyncio.CancelledError

    assert asyncio.run(schedule(action, 900, clock=lambda: now, sleep=wait)) == 0
    assert delays == [expected]
