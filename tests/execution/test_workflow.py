from decimal import Decimal

import pytest

from packages.execution import (
    ExecutionValidationError,
    FillEvidence,
    InvalidTransitionError,
    NoopExecutionPort,
    ObservationStatus,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    OrderWorkflow,
    SubmitLimit,
    SubmitMarket,
    apply_cancel_observation,
    apply_limit_observation,
    apply_market_observation,
    begin_limit,
    request_timeout_cancel,
)


def intent(**overrides):
    values = {
        "client_order_id": "rebalance-1",
        "symbol": "BTCUSDT",
        "side": "BUY",
        "quantity": Decimal("1.00"),
        "quantity_step": Decimal("0.01"),
        "limit_price": Decimal("100"),
        "created_at_ms": 1_000,
        "timeout_at_ms": 2_000,
    }
    values.update(overrides)
    return OrderIntent(**values)


def observation(status, *, qty="0", price=None, at=1_500, reason=None):
    if status is ObservationStatus.CANCELLED and Decimal(qty) > 0 and price is None:
        price = "100"
    fills = ()
    if Decimal(qty) > 0 and price is not None:
        fills = (
            FillEvidence(
                fill_id=f"fill-{at}",
                quantity=Decimal(qty),
                expected_price=Decimal("100"),
                actual_price=Decimal(price),
                fee=Decimal("0.01"),
                funding_fee=Decimal("0"),
                occurred_at_ms=at,
            ),
        )
    return OrderObservation(
        status=status,
        observed_at_ms=at,
        executed_quantity=Decimal(qty),
        average_price=Decimal(price) if price is not None else None,
        venue_order_id="venue-1",
        reason=reason,
        fills=fills,
    )


def opened_workflow():
    workflow = OrderWorkflow(intent())
    transition = begin_limit(workflow, execution_enabled=True, allow_increase=True)
    assert isinstance(transition.command, SubmitLimit)
    opened = apply_limit_observation(
        transition.workflow,
        observation(ObservationStatus.OPEN, at=1_100),
    )
    return opened.workflow


def test_default_port_never_dispatches():
    workflow = OrderWorkflow(intent())
    transition = begin_limit(workflow)
    result = NoopExecutionPort().dispatch(SubmitLimit(workflow.intent))
    assert transition.workflow.status is OrderStatus.BLOCKED
    assert transition.reason == "execution_disabled"
    assert result.status == "blocked"
    assert result.reason == "execution_port_not_configured"


def test_risk_gate_blocks_opening_but_allows_reduce_only():
    assert begin_limit(OrderWorkflow(intent()), execution_enabled=True).reason == "risk_gate_denied_increase"
    reducing = OrderWorkflow(intent(reduce_only=True))
    assert begin_limit(reducing, execution_enabled=True, allow_increase=False).workflow.status is OrderStatus.LIMIT_SUBMITTING


def test_timeout_requires_open_order_and_emits_cancel():
    workflow = opened_workflow()
    with pytest.raises(InvalidTransitionError):
        request_timeout_cancel(workflow, now_ms=1_999)
    transition = request_timeout_cancel(workflow, now_ms=2_000)
    assert transition.workflow.status is OrderStatus.CANCEL_REQUESTED
    assert transition.command.client_order_id == "rebalance-1"


def test_cancel_unknown_quarantines_and_does_not_market_retry():
    workflow = request_timeout_cancel(opened_workflow(), now_ms=2_000).workflow
    transition = apply_cancel_observation(workflow, observation(ObservationStatus.UNKNOWN, at=2_100, reason="timeout"))
    assert transition.workflow.status is OrderStatus.QUARANTINED
    assert transition.command is None
    assert transition.workflow.quarantine_reason == "timeout"


def test_confirmed_cancel_only_submits_25_percent_of_remaining_market_quantity():
    workflow = request_timeout_cancel(opened_workflow(), now_ms=2_000).workflow
    transition = apply_cancel_observation(
        workflow,
        observation(ObservationStatus.CANCELLED, qty="0.20", at=2_100),
    )
    assert transition.workflow.status is OrderStatus.FALLBACK_SUBMITTING
    assert isinstance(transition.command, SubmitMarket)
    assert transition.command.intent.quantity == Decimal("0.20")
    assert transition.command.intent.client_order_id == "rebalance-1:m25"


def test_market_fallback_is_terminal_on_partial_fill_and_is_not_chained():
    workflow = request_timeout_cancel(opened_workflow(), now_ms=2_000).workflow
    fallback = apply_cancel_observation(
        workflow,
        observation(ObservationStatus.CANCELLED, qty="0.20", at=2_100),
    ).workflow
    transition = apply_market_observation(
        fallback,
        observation(ObservationStatus.PARTIALLY_FILLED, qty="0.10", price="101", at=2_200),
    )
    assert transition.workflow.status is OrderStatus.CANCELLED
    assert transition.command is None
    assert transition.reason == "fallback_partially_filled_no_retry"


def test_fills_are_cumulative_and_must_match_requested_quantity():
    transition = begin_limit(OrderWorkflow(intent()), execution_enabled=True, allow_increase=True)
    partial = apply_limit_observation(
        transition.workflow,
        observation(ObservationStatus.PARTIALLY_FILLED, qty="0.40", price="100", at=1_100),
    )
    assert partial.workflow.status is OrderStatus.LIMIT_PARTIALLY_FILLED
    regressed = apply_limit_observation(
        partial.workflow,
        observation(ObservationStatus.PARTIALLY_FILLED, qty="0.30", price="100", at=1_200),
    )
    assert regressed.workflow.status is OrderStatus.QUARANTINED
    overfilled = apply_limit_observation(
        partial.workflow,
        observation(ObservationStatus.FILLED, qty="1.00", price="100", at=1_300),
    )
    assert overfilled.workflow.status is OrderStatus.FILLED
    assert overfilled.workflow.executed_quantity == Decimal("1.00")


def test_invalid_fill_evidence_is_rejected():
    with pytest.raises(ExecutionValidationError):
        observation(ObservationStatus.FILLED)
    with pytest.raises(ExecutionValidationError):
        OrderIntent(
            client_order_id="bad",
            symbol="BTCUSDT",
            side="BUY",
            quantity=Decimal("1.001"),
            quantity_step=Decimal("0.01"),
            limit_price=Decimal("100"),
            created_at_ms=1,
            timeout_at_ms=2,
        )


def test_non_timeout_cancel_is_not_accepted():
    with pytest.raises(InvalidTransitionError):
        apply_cancel_observation(OrderWorkflow(intent()), observation(ObservationStatus.CANCELLED))
