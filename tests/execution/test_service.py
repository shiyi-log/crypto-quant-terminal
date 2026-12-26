from decimal import Decimal

import pytest

from apps.execution import ExecutionService, SQLiteWorkflowStore
from packages.execution import (
    DispatchResult,
    FillEvidence,
    ObservationStatus,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    SubmitMarket,
)


class FakePort:
    def __init__(
        self,
        observations=(),
        *,
        dispatch_status="submitted",
        cancel_status="cancel_requested",
        observer_error=None,
    ):
        self.observations = list(observations)
        self.dispatch_status = dispatch_status
        self.cancel_status = cancel_status
        self.observer_error = observer_error
        self.commands = []
        self.observe_calls = []

    def dispatch(self, command):
        self.commands.append(command)
        status = self.cancel_status if type(command).__name__ == "CancelOrder" else self.dispatch_status
        return DispatchResult(status, "fake", type(command).__name__)

    def observe_order(self, **kwargs):
        self.observe_calls.append(kwargs)
        if self.observer_error:
            raise self.observer_error
        if not self.observations:
            raise TimeoutError("fake timeout")
        return self.observations.pop(0)


def make_intent(reduce_only=False):
    return OrderIntent(
        client_order_id="service-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        quantity_step=Decimal("0.01"),
        limit_price=Decimal("100"),
        created_at_ms=1,
        timeout_at_ms=2,
        reduce_only=reduce_only,
    )


def make_observation(status, *, at, quantity="0", price=None):
    fills = ()
    if Decimal(quantity) > 0:
        assert price is not None
        fills = (
            FillEvidence(
                fill_id=f"fill-{at}",
                quantity=Decimal(quantity),
                expected_price=Decimal("100"),
                actual_price=Decimal(price),
                fee=Decimal("0.01"),
                funding_fee=Decimal("0"),
                realized_pnl=Decimal("0"),
                occurred_at_ms=at,
            ),
        )
    return OrderObservation(
        status=status,
        observed_at_ms=at,
        executed_quantity=Decimal(quantity),
        average_price=Decimal(price) if price is not None else None,
        venue_order_id="venue-1",
        fills=fills,
    )


def make_enabled_service(tmp_path, port):
    return ExecutionService(
        port=port,
        execution_enabled=True,
        allow_increase=True,
        store=SQLiteWorkflowStore(tmp_path / "execution.sqlite3"),
    )


def test_service_defaults_to_blocked_and_keeps_workflow_audit():
    service = ExecutionService()
    result = service.start(make_intent())
    assert result.transition.workflow.status is OrderStatus.BLOCKED
    assert result.dispatch is None
    assert service.blocked()
    assert not service.has_open_work()


def test_service_rejects_duplicate_intents():
    service = ExecutionService()
    service.start(make_intent())
    try:
        service.start(make_intent())
    except ValueError as error:
        assert "duplicate" in str(error)
    else:
        raise AssertionError("duplicate intent was accepted")


@pytest.mark.parametrize("poll", [True, False])
def test_standby_never_cancels_a_restored_open_order(tmp_path, poll):
    from packages.execution import OrderWorkflow

    store = SQLiteWorkflowStore(tmp_path / "restore.sqlite3")
    try:
        store.save(OrderWorkflow(make_intent(), OrderStatus.LIMIT_OPEN, venue_order_id="venue-1"))
        port = FakePort([make_observation(ObservationStatus.OPEN, at=3)])
        service = ExecutionService(port=port, execution_enabled=False, store=store)
        action = service.advance if poll else service.timeout
        result = action("service-1", now_ms=3)
        assert port.commands == []
        assert result.dispatch is None
        assert result.transition.command is None
        assert result.transition.reason == "execution_disabled"
        assert store.load_all()[0].status is OrderStatus.LIMIT_OPEN
    finally:
        store.close()


def test_advance_polls_limit_then_times_out_to_cancel_and_market_fallback(tmp_path):
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
            make_observation(ObservationStatus.CANCELLED, at=3, quantity="0.20", price="100"),
        ]
    )
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())

    opened = service.advance("service-1", now_ms=1)
    assert opened.transition.workflow.status is OrderStatus.LIMIT_OPEN
    assert len(port.observe_calls) == 1

    cancel = service.advance("service-1", now_ms=2)
    assert cancel.transition.workflow.status is OrderStatus.CANCEL_REQUESTED
    assert type(port.commands[-1]).__name__ == "CancelOrder"
    assert len(port.observe_calls) == 2

    fallback = service.advance("service-1", now_ms=3)
    assert fallback.transition.workflow.status is OrderStatus.FALLBACK_SUBMITTING
    assert isinstance(port.commands[-1], SubmitMarket)
    assert port.commands[-1].intent.quantity == Decimal("0.20")
    assert port.observe_calls[-1]["client_order_id"] == "service-1"


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("restart_before_confirmation", [False, True])
def test_stop_increase_during_cancel_prevents_opening_fallback(
    tmp_path, direct, restart_before_confirmation
):
    cancelled = make_observation(
        ObservationStatus.CANCELLED, at=3, quantity="0.20", price="99"
    )
    port = FakePort([make_observation(ObservationStatus.OPEN, at=2), cancelled])
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    cancel = service.advance("service-1", now_ms=2)
    assert cancel.transition.workflow.status is OrderStatus.CANCEL_REQUESTED

    service.stop_increase()
    if restart_before_confirmation:
        # Restarting with trading enabled must not revive an old opening fallback.
        service = make_enabled_service(tmp_path, port)
    result = (
        service.observe_cancel("service-1", cancelled)
        if direct
        else service.advance("service-1", now_ms=3)
    )

    workflow = result.transition.workflow
    assert result.dispatch is None
    assert result.transition.command is None
    assert result.transition.reason == "fallback_blocked"
    assert workflow.status is OrderStatus.CANCELLED
    assert workflow.executed_quantity == cancelled.executed_quantity
    assert workflow.average_price == cancelled.average_price
    assert workflow.fills == cancelled.fills
    assert workflow.fallback is None
    assert workflow.fallback_executed_quantity == 0
    assert workflow.fallback_fills == ()

    restored = make_enabled_service(tmp_path, port)
    assert restored.workflows == (workflow,)
    assert not restored.has_open_work()
    assert restored.advance("service-1", now_ms=4).dispatch is None
    assert not any(isinstance(command, SubmitMarket) for command in port.commands)


def test_stop_while_saving_fallback_intent_prevents_dispatch(tmp_path):
    class StopDuringSave(SQLiteWorkflowStore):
        def save(self, workflow):
            super().save(workflow)
            if workflow.status is OrderStatus.FALLBACK_SUBMITTING:
                service.stop_increase()

    port = FakePort([
        make_observation(ObservationStatus.OPEN, at=2),
        make_observation(ObservationStatus.CANCELLED, at=3),
    ])
    store = StopDuringSave(tmp_path / "execution.sqlite3")
    service = ExecutionService(
        port=port, execution_enabled=True, allow_increase=True, store=store
    )
    service.start(make_intent())
    service.advance("service-1", now_ms=2)
    result = service.advance("service-1", now_ms=3)
    assert result.dispatch is None
    assert result.transition.workflow.status is OrderStatus.CANCELLED
    assert result.transition.workflow.fallback is None
    assert result.transition.workflow.fills == ()
    assert store.load_all() == (result.transition.workflow,)
    assert not any(isinstance(command, SubmitMarket) for command in port.commands)
    store.close()


def test_stop_increase_preserves_reduce_only_fallback(tmp_path):
    port = FakePort([
        make_observation(ObservationStatus.OPEN, at=2),
        make_observation(ObservationStatus.CANCELLED, at=3),
    ])
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent(reduce_only=True))
    service.advance("service-1", now_ms=2)
    service.stop_increase()
    result = service.advance("service-1", now_ms=3)

    assert result.transition.workflow.status is OrderStatus.FALLBACK_SUBMITTING
    assert isinstance(port.commands[-1], SubmitMarket)
    assert port.commands[-1].intent.reduce_only is True
    assert port.commands[-1].intent.quantity == Decimal("0.25")


@pytest.mark.parametrize("execution_enabled,reduce_only", [(True, False), (False, True)])
def test_recovered_cancel_checks_current_permissions(tmp_path, execution_enabled, reduce_only):
    port = FakePort([
        make_observation(ObservationStatus.OPEN, at=2),
        make_observation(ObservationStatus.CANCELLED, at=3),
    ])
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent(reduce_only=reduce_only))
    service.advance("service-1", now_ms=2)
    recovered = ExecutionService(
        port=port,
        execution_enabled=execution_enabled,
        allow_increase=False,
        store=SQLiteWorkflowStore(tmp_path / "execution.sqlite3"),
    )
    result = recovered.advance("service-1", now_ms=3)
    assert result.transition.workflow.status is OrderStatus.CANCELLED
    assert result.transition.workflow.fills == ()
    assert result.dispatch is None
    assert not any(isinstance(command, SubmitMarket) for command in port.commands)


def test_advance_polls_fallback_by_its_own_client_order_id(tmp_path):
    fallback_filled = make_observation(
        ObservationStatus.FILLED,
        at=4,
        quantity="0.25",
        price="101",
    )
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
            make_observation(ObservationStatus.CANCELLED, at=3),
            fallback_filled,
        ]
    )
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    service.advance("service-1", now_ms=1)
    service.advance("service-1", now_ms=2)
    # The limit cancel has no fill, so the fallback quantity is 0.25.
    service.advance("service-1", now_ms=3)
    filled = service.advance("service-1", now_ms=4)
    assert filled.transition.workflow.status is OrderStatus.FILLED
    assert port.observe_calls[-1]["client_order_id"] == "service-1:m25"
    assert port.observe_calls[-1]["venue_order_id"] is None


def test_advance_quarantines_unknown_order_status(tmp_path):
    port = FakePort([make_observation(ObservationStatus.UNKNOWN, at=1)])
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    result = service.advance("service-1", now_ms=1)
    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert result.transition.workflow.quarantine_reason == "limit_order_status_unknown"
    assert not service.has_open_work()


def test_advance_quarantines_observation_timeout_and_network_failures(tmp_path):
    for error in (TimeoutError("slow"), OSError("offline")):
        port = FakePort(observer_error=error)
        service = ExecutionService(
            port=port,
            execution_enabled=True,
            allow_increase=True,
            store=SQLiteWorkflowStore(tmp_path / f"{type(error).__name__}.sqlite3"),
        )
        service.start(make_intent())
        result = service.advance("service-1", now_ms=1)
        assert result.transition.workflow.status is OrderStatus.QUARANTINED
        assert result.transition.workflow.quarantine_reason == f"order_observation_failed:{type(error).__name__}"


def test_advance_quarantines_when_port_has_no_observer(tmp_path):
    class SubmitOnlyPort:
        def dispatch(self, command):
            return DispatchResult("submitted", "accepted", type(command).__name__)

    service = make_enabled_service(tmp_path, SubmitOnlyPort())
    service.start(make_intent())
    result = service.advance("service-1", now_ms=1)
    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert result.transition.workflow.quarantine_reason == "order_observer_not_configured"


def test_advance_quarantines_cancel_unknown_without_market_fallback(tmp_path):
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
            make_observation(ObservationStatus.UNKNOWN, at=3),
        ]
    )
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    service.advance("service-1", now_ms=1)
    service.advance("service-1", now_ms=2)
    before = len(port.commands)
    result = service.advance("service-1", now_ms=3)
    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert len(port.commands) == before


def test_pending_limit_submission_at_timeout_is_quarantined(tmp_path):
    port = FakePort([make_observation(ObservationStatus.PENDING, at=2)])
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    result = service.advance("service-1", now_ms=2)
    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert result.transition.workflow.quarantine_reason == "limit_submission_unresolved_at_timeout"


def test_dispatch_network_result_quarantines_order(tmp_path):
    port = FakePort([make_observation(ObservationStatus.OPEN, at=1)], dispatch_status="unknown")
    service = make_enabled_service(tmp_path, port)
    result = service.start(make_intent())
    assert result.transition.workflow.status is OrderStatus.QUARANTINED


def test_unrecognized_dispatch_result_quarantines_order(tmp_path):
    port = FakePort([make_observation(ObservationStatus.OPEN, at=1)], dispatch_status="accepted-ish")
    service = make_enabled_service(tmp_path, port)

    result = service.start(make_intent())

    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert result.transition.workflow.quarantine_reason == "dispatch_unrecognized_status:accepted-ish"


def test_cancel_dispatch_rejection_quarantines_possible_open_order(tmp_path):
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
        ],
        cancel_status="rejected",
    )
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    service.advance("service-1", now_ms=1)
    result = service.advance("service-1", now_ms=2)
    assert result.transition.workflow.status is OrderStatus.QUARANTINED
    assert result.transition.workflow.quarantine_reason == "cancel_dispatch_rejected"


def test_fallback_open_is_quarantined_after_bounded_timeout(tmp_path):
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
            make_observation(ObservationStatus.CANCELLED, at=3),
            make_observation(ObservationStatus.PARTIALLY_FILLED, at=4, quantity="0.10", price="101"),
        ]
    )
    service = make_enabled_service(tmp_path, port)
    service.start(make_intent())
    service.advance("service-1", now_ms=1)
    service.advance("service-1", now_ms=2)
    service.advance("service-1", now_ms=3)
    partial = service.advance("service-1", now_ms=4)
    assert partial.transition.workflow.status is OrderStatus.FALLBACK_OPEN

    timed_out = service.advance("service-1", now_ms=60_004)

    assert timed_out.transition.workflow.status is OrderStatus.QUARANTINED
    assert timed_out.transition.workflow.quarantine_reason == "fallback_order_timeout"
    assert not service.has_open_work()


def test_execution_enabled_requires_durable_store():
    with pytest.raises(ValueError, match="durable workflow store"):
        ExecutionService(
            port=FakePort(),
            execution_enabled=True,
            allow_increase=True,
            store=SQLiteWorkflowStore(":memory:"),
        )


def test_active_workflow_recovers_after_process_restart(tmp_path):
    path = tmp_path / "execution.sqlite3"
    first_port = FakePort()
    first_store = SQLiteWorkflowStore(path)
    first_service = ExecutionService(
        port=first_port,
        execution_enabled=True,
        allow_increase=True,
        store=first_store,
    )
    first_service.start(make_intent())
    first_store.close()

    recovery_port = FakePort([make_observation(ObservationStatus.OPEN, at=1)])
    recovered_store = SQLiteWorkflowStore(path)
    recovered_service = ExecutionService(
        port=recovery_port,
        execution_enabled=True,
        allow_increase=True,
        store=recovered_store,
    )
    assert recovered_service.workflows[0].status is OrderStatus.LIMIT_SUBMITTING

    result = recovered_service.advance("service-1", now_ms=1)

    assert result.transition.workflow.status is OrderStatus.LIMIT_OPEN
    assert recovery_port.observe_calls[0]["client_order_id"] == "service-1"
    recovered_store.close()


def test_fallback_fill_evidence_survives_process_restart(tmp_path):
    path = tmp_path / "execution.sqlite3"
    port = FakePort(
        [
            make_observation(ObservationStatus.OPEN, at=1),
            make_observation(ObservationStatus.OPEN, at=2),
            make_observation(ObservationStatus.CANCELLED, at=3),
            make_observation(ObservationStatus.PARTIALLY_FILLED, at=4, quantity="0.10", price="101"),
        ]
    )
    store = SQLiteWorkflowStore(path)
    service = ExecutionService(
        port=port,
        execution_enabled=True,
        allow_increase=True,
        store=store,
    )
    service.start(make_intent())
    service.advance("service-1", now_ms=1)
    service.advance("service-1", now_ms=2)
    service.advance("service-1", now_ms=3)
    partial = service.advance("service-1", now_ms=4)
    assert partial.transition.workflow.fallback_fills
    store.close()

    recovered_store = SQLiteWorkflowStore(path)
    recovered = ExecutionService(
        port=FakePort(),
        execution_enabled=True,
        allow_increase=True,
        store=recovered_store,
    )
    restored = recovered.workflows[0]
    assert restored.status is OrderStatus.FALLBACK_OPEN
    assert tuple(fill.fill_id for fill in restored.fallback_fills) == ("fill-4",)
    recovered_store.close()


def test_two_execution_workers_cannot_dispatch_same_client_id(tmp_path):
    port=FakePort()
    first=make_enabled_service(tmp_path,port)
    second=make_enabled_service(tmp_path,port)
    first.start(make_intent())
    with pytest.raises(ValueError,match="duplicate"):
        second.start(make_intent())
    assert len(port.commands)==1


@pytest.mark.parametrize("problem",["none","price","position","age","unexpected","quantity","fee","unknown"])
def test_durable_execution_rechecks_fills_and_venue_positions(tmp_path,problem):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account, Position
    fill=make_observation(ObservationStatus.FILLED,at=2,quantity="1",price="100")
    service=make_enabled_service(tmp_path,FakePort([fill]))
    service.start(make_intent())
    service.advance("service-1",now_ms=2)
    now=90000
    position=Position(symbol="BTCUSDT",side="long",quantity=Decimal("1"),entry_price=Decimal("100"))
    positions=(position,)
    if problem=="position":
        positions=()
    if problem=="unexpected":
        positions+=(position.model_copy(update={"symbol":"ETHUSDT"}),)
    if problem=="quantity":
        positions=(position.model_copy(update={"quantity":Decimal("2")}),)
    if problem=="price":
        fill=replace(fill,fills=(replace(fill.fills[0],actual_price=Decimal("99")),))
    if problem=="fee":
        fill=replace(fill,fills=(replace(fill.fills[0],fee=Decimal("1")),))
    if problem=="unknown":
        fill=replace(fill,status=ObservationStatus.UNKNOWN)
    port=FakePort([replace(fill,observed_at_ms=now)])
    restored=ReconciledExecutionService(store=SQLiteWorkflowStore(tmp_path/"execution.sqlite3"),
        port=port,clock_ms=lambda:now,account_reader=lambda:Account(positions=positions,
            as_of_ms=1 if problem=="age" else now))
    result=restored.reconcile_execution(client_order_ids=("service-1",),workflows=restored.workflows)
    assert all(result.values())==(problem=="none")
    assert port.commands==[]


def test_reconcile_partial_cancel_and_fallback_as_distinct_orders(tmp_path):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account,Position
    limit=make_observation(ObservationStatus.CANCELLED,at=3,quantity="0.20",price="100")
    market=replace(make_observation(ObservationStatus.FILLED,at=4,quantity="0.20",price="101"),
                   venue_order_id="fallback")
    port=FakePort([make_observation(ObservationStatus.OPEN,at=2),limit,market])
    service=make_enabled_service(tmp_path,port)
    service.start(make_intent())
    for at in (2,3,4):
        service.advance("service-1",now_ms=at)
    account=Account(positions=(Position(symbol="BTCUSDT",side="long",quantity=".4",entry_price="100.5"),),as_of_ms=5)
    observer=FakePort([replace(limit,observed_at_ms=5),replace(market,observed_at_ms=5)])
    restored=ReconciledExecutionService(store=SQLiteWorkflowStore(tmp_path/"execution.sqlite3"),
        port=observer,clock_ms=lambda:5,account_reader=lambda:account)
    result=restored.reconcile_execution(client_order_ids=("service-1",),workflows=restored.workflows)
    assert result=={"orders_reconciled":True,"positions_reconciled":True}
    assert [row["client_order_id"] for row in observer.observe_calls]==["service-1",restored.workflows[0].fallback.client_order_id]
    assert not observer.commands


@pytest.mark.parametrize("indices,ids", [
    ((), ("a", "b")), ((0,), ("a", "b")), ((0, 1, 1), ("a", "b")),
    ((0, 1), ("a", "b", "b")),
])
def test_recovery_rejects_missing_or_repeated_workflows(tmp_path, indices, ids):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    for key in ("a", "b"):
        store.save(OrderWorkflow(replace(make_intent(), client_order_id=key), OrderStatus.CANCELLED))
    port = FakePort([make_observation(ObservationStatus.CANCELLED, at=5)] * 3)
    recovery = ReconciledExecutionService(store=store, port=port, clock_ms=lambda: 5,
        account_reader=lambda: Account(positions=(), as_of_ms=5))
    selected = tuple(recovery.workflows[i] for i in indices)
    result = recovery.reconcile_execution(client_order_ids=ids, workflows=selected)
    assert result == {"orders_reconciled": False, "positions_reconciled": False}
    assert not port.observe_calls
    store.close()


@pytest.mark.parametrize("change", ["new", "updated"])
def test_recovery_rejects_concurrent_workflow_writes(tmp_path, change):
    from contextlib import closing
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    path = tmp_path / "orders.sqlite3"
    original = OrderWorkflow(make_intent(), OrderStatus.CANCELLED)
    intent = replace(original.intent, client_order_id="second") if change == "new" else original.intent
    pending = OrderWorkflow(intent, OrderStatus.LIMIT_OPEN)

    def read_account():
        with closing(SQLiteWorkflowStore(path)) as writer:
            writer.save(pending)
        return Account(positions=(), as_of_ms=5)

    with closing(SQLiteWorkflowStore(path)) as store:
        store.save(original)
        port = FakePort([make_observation(ObservationStatus.CANCELLED, at=5)])
        recovery = ReconciledExecutionService(
            store=store, port=port, clock_ms=lambda: 5, account_reader=read_account,
        )
        result = recovery.reconcile_execution(client_order_ids=("service-1",), workflows=(original,))
        assert pending in store.load_all()
        assert result == {"orders_reconciled": False, "positions_reconciled": False}
        assert not port.commands


@pytest.mark.parametrize("problem", ["initial_error", "final_error", "final_delay"])
def test_recovery_rejects_unavailable_or_slow_workflow_reads(tmp_path, problem):
    from contextlib import closing
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    now = 90_000
    account_read = False

    class UnreliableStore(SQLiteWorkflowStore):
        def load_all(self):
            nonlocal now
            if problem == "initial_error" or (account_read and problem == "final_error"):
                raise OSError("workflow store unavailable")
            if account_read and problem == "final_delay":
                now += 60_001
            return super().load_all()

    def read_account():
        nonlocal account_read
        account_read = True
        return Account(positions=(), as_of_ms=now)

    with closing(UnreliableStore(tmp_path / "orders.sqlite3")) as store:
        original = OrderWorkflow(make_intent(), OrderStatus.CANCELLED)
        store.save(original)
        port = FakePort([make_observation(ObservationStatus.CANCELLED, at=now)])
        recovery = ReconciledExecutionService(
            store=store, port=port, clock_ms=lambda: now, account_reader=read_account,
        )
        result = recovery.reconcile_execution(client_order_ids=("service-1",), workflows=(original,))
        assert result == {"orders_reconciled": False, "positions_reconciled": False}
        assert account_read == (problem != "initial_error")
        assert not port.commands


@pytest.mark.parametrize("has_fallback,observed", [
    (False, [ObservationStatus.OPEN]),
    (True, [ObservationStatus.OPEN, ObservationStatus.CANCELLED]),
    (True, [ObservationStatus.CANCELLED, ObservationStatus.OPEN]),
])
def test_recovery_rejects_still_open_orders_after_cancellation(tmp_path, has_fallback, observed):
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import FallbackIntent, OrderWorkflow

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    fallback = FallbackIntent("fb", "service-1", "BTCUSDT", "BUY", Decimal(".25"), False, 3)
    store.save(OrderWorkflow(make_intent(), OrderStatus.CANCELLED,
                             fallback=fallback if has_fallback else None))
    port = FakePort([make_observation(status, at=5) for status in observed])
    recovery = ReconciledExecutionService(store=store, port=port, clock_ms=lambda: 5,
        account_reader=lambda: Account(positions=(), as_of_ms=5))
    result = recovery.reconcile_execution(client_order_ids=("service-1",), workflows=recovery.workflows)
    assert result == {"orders_reconciled": False, "positions_reconciled": False}
    store.close()


@pytest.mark.parametrize("sell,remaining,entry", [("1", "long", "100"), ("2", None, None),
                                                  ("3", "short", "110")])
def test_recovery_replays_by_fill_time_across_reductions_and_reversals(tmp_path, sell, remaining, entry):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account, Position
    from packages.execution import OrderWorkflow

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    # SQLite 按订单号排序，特意让第二笔成交先被读到。
    observations = []
    for key, side, qty, price, at in [("z", "BUY", "2", "100", 3), ("a", "SELL", sell, "110", 4)]:
        intent = replace(make_intent(), client_order_id=key, side=side, quantity=Decimal(qty))
        obs = make_observation(ObservationStatus.FILLED, at=at, quantity=qty, price=price)
        observations.append(obs)
        store.save(OrderWorkflow(intent, OrderStatus.FILLED, executed_quantity=Decimal(qty),
                                 average_price=Decimal(price), fills=obs.fills))
    positions = () if remaining is None else (
        Position(symbol="BTCUSDT", side=remaining, quantity="1", entry_price=entry),)
    port = FakePort([*reversed(observations), *observations])
    recovery = ReconciledExecutionService(store=store, port=port, clock_ms=lambda: 5,
        account_reader=lambda: Account(positions=positions, as_of_ms=5))
    for selected in (recovery.workflows, tuple(reversed(recovery.workflows))):
        result = recovery.reconcile_execution(client_order_ids=("a", "z"), workflows=selected)
        assert result == {"orders_reconciled": True, "positions_reconciled": True}
    store.close()


@pytest.mark.parametrize("delays,account_delay,expected", [
    ((1, 2), 1, True),
    ((30_000, 30_000), 0, True),
    ((30_000, 30_001), 0, False),
    ((1, 2), 60_000, False),
])
def test_recovery_rechecks_earlier_orders_after_slow_reads(tmp_path, delays, account_delay, expected):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    now = 90_000

    class DelayedPort(FakePort):
        def observe_order(self, **kwargs):
            nonlocal now
            now += delays[len(self.observe_calls)]
            self.observe_calls.append(kwargs)
            return make_observation(ObservationStatus.CANCELLED, at=kwargs["observed_at_ms"])

    def read_account():
        nonlocal now
        now += account_delay
        return Account(positions=(), as_of_ms=now)

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    try:
        for key in ("a", "b"):
            intent = replace(make_intent(), client_order_id=key)
            store.save(OrderWorkflow(intent, OrderStatus.CANCELLED))
        port = DelayedPort()
        recovery = ReconciledExecutionService(
            store=store, port=port, clock_ms=lambda: now, account_reader=read_account,
        )
        result = recovery.reconcile_execution(client_order_ids=("a", "b"), workflows=recovery.workflows)
        assert result == {"orders_reconciled": expected, "positions_reconciled": expected}
        assert [row["observed_at_ms"] for row in port.observe_calls] == [90_000, 90_000 + delays[0]]
        assert not port.commands
    finally:
        store.close()


@pytest.mark.parametrize("offset,expected", [(0, True), (1, False), (-60_001, False)])
def test_recovery_checks_order_timestamp_at_response(tmp_path, offset, expected):
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    now = 90_000

    class TimestampedPort(FakePort):
        def observe_order(self, **kwargs):
            nonlocal now
            now += 10
            return make_observation(ObservationStatus.CANCELLED, at=now + offset)

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    try:
        store.save(OrderWorkflow(make_intent(), OrderStatus.CANCELLED))
        recovery = ReconciledExecutionService(
            store=store, port=TimestampedPort(), clock_ms=lambda: now,
            account_reader=lambda: Account(positions=(), as_of_ms=now),
        )
        result = recovery.reconcile_execution(
            client_order_ids=("service-1",), workflows=recovery.workflows,
        )
        assert result == {"orders_reconciled": expected, "positions_reconciled": expected}
    finally:
        store.close()


def test_recovery_rechecks_account_age_after_position_replay(tmp_path):
    from apps.execution.recovery import ReconciledExecutionService
    from packages.domain import Account

    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    try:
        times = iter((90_000, 90_001))
        recovery = ReconciledExecutionService(
            store=store, port=FakePort(), clock_ms=lambda: next(times),
            account_reader=lambda: Account(positions=(), as_of_ms=30_000),
        )
        result = recovery.reconcile_execution(client_order_ids=(), workflows=())
        assert result == {"orders_reconciled": True, "positions_reconciled": False}
    finally:
        store.close()


@pytest.mark.parametrize("initial,first,second,price,expected", [
    ("1", "-1", "-1", "110", None),  # 卖出反手，无法判断哪笔是新空仓的成本。
    ("-1", "1", "1", "110", None),
    ("1", "-2", "-3", "110", None),  # 单笔成交也可能跨过零仓位。
    ("1", "-1", "-1", "100", ("-1", "100")),
    ("2", "-1", "-1", "110", ()),
    ("3", "-1", "-1", "110", ("1", "90")),
    ("1", "1", "1", "110", ("3", "100")),
    ("1", "-1", "1", "110", None),
])
def test_replay_same_ms_requires_unambiguous_cost(initial, first, second, price, expected):
    from dataclasses import replace
    from apps.execution.recovery import replay_positions
    from packages.execution import OrderWorkflow

    def filled(key, signed, cost, at):
        amount = Decimal(signed)
        intent = replace(make_intent(), client_order_id=key,
                         side="BUY" if amount > 0 else "SELL", quantity=abs(amount))
        obs = make_observation(ObservationStatus.FILLED, at=at, quantity=str(abs(amount)), price=cost)
        return OrderWorkflow(intent, OrderStatus.FILLED, executed_quantity=abs(amount),
                             average_price=Decimal(cost), fills=(replace(obs.fills[0], fill_id=key),))

    workflows = (filled("8", initial, "90", 3), filled("9", first, "100", 4),
                 filled("10", second, price, 4))
    positions = None if expected is None else {}
    if expected:
        positions = {"BTCUSDT": (Decimal(expected[0]), Decimal(expected[1]))}
    for selected in (workflows, tuple(reversed(workflows))):
        assert replay_positions(selected) == positions


def test_replay_rejects_missing_persisted_fill_even_if_account_is_flat(tmp_path):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService, replay_positions
    from packages.domain import Account
    from packages.execution import OrderWorkflow

    filled = make_observation(ObservationStatus.FILLED, at=2, quantity="1", price="100")
    workflow = OrderWorkflow(make_intent(), OrderStatus.FILLED, executed_quantity=Decimal("1"),
                             average_price=Decimal("100"), fills=filled.fills)
    store = SQLiteWorkflowStore(tmp_path / "execution.sqlite3")
    try:
        store.save(replace(workflow, fills=()))
        port = FakePort([filled])
        recovery = ReconciledExecutionService(
            store=store, port=port, clock_ms=lambda: 3,
            account_reader=lambda: Account(positions=(), as_of_ms=3),
        )
        saved = recovery.workflows
        result = recovery.reconcile_execution(client_order_ids=("service-1",), workflows=saved)
        assert result == {"orders_reconciled": False, "positions_reconciled": False}
        assert not port.commands
        assert replay_positions(saved) is None
    finally:
        store.close()


@pytest.mark.parametrize("damage", ["primary", "fallback", "missing_detail", "changed_detail", "duplicate"])
def test_replay_requires_complete_limit_and_fallback_evidence(damage):
    from dataclasses import replace
    from apps.execution.recovery import replay_positions
    from packages.execution import FallbackIntent, OrderWorkflow

    primary = make_observation(ObservationStatus.CANCELLED, at=3, quantity=".5", price="100")
    market = make_observation(ObservationStatus.FILLED, at=4, quantity=".5", price="102")
    workflow = OrderWorkflow(
        make_intent(), OrderStatus.FILLED, executed_quantity=primary.executed_quantity,
        fallback=FallbackIntent("fallback", "service-1", "BTCUSDT", "BUY", Decimal(".5"), False, 3),
        fallback_executed_quantity=market.executed_quantity, fallback_fills=market.fills,
        fills=primary.fills + market.fills,
    )
    assert replay_positions((workflow,)) == {"BTCUSDT": (Decimal("1"), Decimal("101"))}
    corrupted = {
        "primary": replace(workflow, fills=market.fills),
        "fallback": replace(workflow, fills=primary.fills),
        "missing_detail": replace(workflow, fallback_fills=()),
        "changed_detail": replace(workflow, fallback_fills=(
            replace(market.fills[0], actual_price=Decimal("103")),
        )),
        "duplicate": replace(workflow, fills=market.fills * 2),
    }
    assert replay_positions((corrupted[damage],)) is None


@pytest.mark.parametrize("second_symbol,valid", [("BTCUSDT", False), ("ETHUSDT", True)])
def test_recovery_requires_unique_fill_ids_per_symbol_across_orders(tmp_path, second_symbol, valid):
    from dataclasses import replace
    from apps.execution.recovery import ReconciledExecutionService, replay_positions
    from packages.domain import Account, Position
    from packages.execution import OrderWorkflow

    observed = make_observation(ObservationStatus.FILLED, at=3, quantity="1", price="100")
    store = SQLiteWorkflowStore(tmp_path / "orders.sqlite3")
    try:
        symbols = ("BTCUSDT", second_symbol)
        for key, symbol in zip(("a", "b"), symbols, strict=True):
            intent = replace(make_intent(), client_order_id=key, symbol=symbol)
            store.save(OrderWorkflow(intent, OrderStatus.FILLED, executed_quantity=Decimal("1"),
                                     average_price=Decimal("100"), fills=observed.fills))
        # 同一合约重复计入时，账户数量恰好等于错误累计的两份成交。
        positions = tuple(Position(symbol=s, side="long", quantity=Decimal(symbols.count(s)), entry_price="100")
                          for s in sorted(set(symbols)))
        port = FakePort([observed, observed])
        recovery = ReconciledExecutionService(
            store=store, port=port, clock_ms=lambda: 5,
            account_reader=lambda: Account(positions=positions, as_of_ms=5),
        )
        saved = recovery.workflows
        result = recovery.reconcile_execution(client_order_ids=("a", "b"), workflows=saved)
        assert result == {"orders_reconciled": valid, "positions_reconciled": valid}
        expected = {s: (Decimal("1"), Decimal("100")) for s in symbols} if valid else None
        assert replay_positions(saved) == expected
        assert not port.commands
    finally:
        store.close()
