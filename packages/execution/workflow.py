"""Pure order workflow transitions with a blocked adapter by default."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_FLOOR
from enum import StrEnum
from typing import Protocol, TypeAlias

ZERO = Decimal("0")
FALLBACK_FRACTION = Decimal("0.25")
_SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class ExecutionValidationError(ValueError):
    """Raised when an order command or venue observation is invalid."""


class InvalidTransitionError(RuntimeError):
    """Raised when evidence is applied to an incompatible workflow state."""


def _decimal(value: Decimal, name: str, *, allow_zero: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ExecutionValidationError(f"{name} must be a finite Decimal")
    if value < ZERO or (not allow_zero and value == ZERO):
        raise ExecutionValidationError(f"invalid {name}")
    return value


def _signed_decimal(value: Decimal, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ExecutionValidationError(f"{name} must be a finite Decimal")
    return value


def _timestamp(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExecutionValidationError(f"{name} must be a non-negative integer")
    return value


def _symbol(value: str) -> str:
    if not isinstance(value, str) or not _SYMBOL.fullmatch(value):
        raise ExecutionValidationError("symbol must be an uppercase Binance-style contract symbol")
    return value


def _client_id(value: str) -> str:
    if not isinstance(value, str) or not _CLIENT_ID.fullmatch(value):
        raise ExecutionValidationError("client_order_id must contain 1 to 64 safe characters")
    return value


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """An opening or reducing limit order proposal. Prices and sizes are exact."""

    client_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    quantity_step: Decimal
    limit_price: Decimal
    created_at_ms: int
    timeout_at_ms: int
    reduce_only: bool = False
    strategy_id: str = ""

    def __post_init__(self) -> None:
        _client_id(self.client_order_id)
        _symbol(self.symbol)
        if self.side not in {"BUY", "SELL"}:
            raise ExecutionValidationError("side must be BUY or SELL")
        _decimal(self.quantity, "quantity")
        _decimal(self.quantity_step, "quantity_step")
        _decimal(self.limit_price, "limit_price")
        _timestamp(self.created_at_ms, "created_at_ms")
        _timestamp(self.timeout_at_ms, "timeout_at_ms")
        if self.timeout_at_ms <= self.created_at_ms:
            raise ExecutionValidationError("timeout_at_ms must be after created_at_ms")
        if self.quantity % self.quantity_step != ZERO:
            raise ExecutionValidationError("quantity must be a multiple of quantity_step")
        if type(self.reduce_only) is not bool:
            raise ExecutionValidationError("reduce_only must be a bool")
        if not isinstance(self.strategy_id, str):
            raise ExecutionValidationError("strategy_id must be a string")


class OrderStatus(StrEnum):
    READY = "ready"
    LIMIT_SUBMITTING = "limit_submitting"
    LIMIT_OPEN = "limit_open"
    LIMIT_PARTIALLY_FILLED = "limit_partially_filled"
    CANCEL_REQUESTED = "cancel_requested"
    FALLBACK_SUBMITTING = "fallback_submitting"
    FALLBACK_OPEN = "fallback_open"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    QUARANTINED = "quarantined"


class ObservationStatus(StrEnum):
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    PENDING = "pending"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FillEvidence:
    """One immutable fill record with the complete cost evidence."""

    fill_id: str
    quantity: Decimal
    expected_price: Decimal
    actual_price: Decimal
    fee: Decimal
    funding_fee: Decimal
    occurred_at_ms: int

    def __post_init__(self) -> None:
        _client_id(self.fill_id)
        _decimal(self.quantity, "fill quantity")
        _decimal(self.expected_price, "expected price")
        _decimal(self.actual_price, "actual price")
        _decimal(self.fee, "fee", allow_zero=True)
        _signed_decimal(self.funding_fee, "funding_fee")
        _timestamp(self.occurred_at_ms, "fill occurred_at_ms")


@dataclass(frozen=True, slots=True)
class OrderObservation:
    """Authoritative status evidence received from a paper or venue adapter."""

    status: ObservationStatus
    observed_at_ms: int
    executed_quantity: Decimal = ZERO
    average_price: Decimal | None = None
    venue_order_id: str | None = None
    reason: str | None = None
    fills: tuple[FillEvidence, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.status, ObservationStatus):
            try:
                object.__setattr__(self, "status", ObservationStatus(self.status))
            except (TypeError, ValueError) as exc:
                raise ExecutionValidationError("status must be a known ObservationStatus") from exc
        _timestamp(self.observed_at_ms, "observed_at_ms")
        _decimal(self.executed_quantity, "executed_quantity", allow_zero=True)
        if self.average_price is not None:
            _decimal(self.average_price, "average_price")
        if self.venue_order_id is not None and not self.venue_order_id:
            raise ExecutionValidationError("venue_order_id must be non-empty when provided")
        if self.reason is not None and not isinstance(self.reason, str):
            raise ExecutionValidationError("reason must be a string when provided")
        if isinstance(self.fills, list):
            object.__setattr__(self, "fills", tuple(self.fills))
        if not isinstance(self.fills, tuple) or not all(isinstance(fill, FillEvidence) for fill in self.fills):
            raise ExecutionValidationError("fills must be a tuple of FillEvidence")
        if self.status is ObservationStatus.FILLED and self.executed_quantity == ZERO:
            raise ExecutionValidationError("filled observations must include executed quantity")
        # A cancellation response may carry a cumulative executed quantity while
        # omitting the venue's average price. The already recorded workflow
        # price is retained in that case. Fill observations themselves need a
        # price for auditability.
        if (
            self.executed_quantity > ZERO
            and self.average_price is None
            and self.status in {ObservationStatus.FILLED, ObservationStatus.PARTIALLY_FILLED}
        ):
            raise ExecutionValidationError("fill evidence must include an average price")


@dataclass(frozen=True, slots=True)
class FallbackIntent:
    client_order_id: str
    parent_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    reduce_only: bool
    created_at_ms: int

    def __post_init__(self) -> None:
        _client_id(self.client_order_id)
        _client_id(self.parent_order_id)
        _symbol(self.symbol)
        if self.side not in {"BUY", "SELL"}:
            raise ExecutionValidationError("side must be BUY or SELL")
        _decimal(self.quantity, "quantity")
        _timestamp(self.created_at_ms, "created_at_ms")
        if type(self.reduce_only) is not bool:
            raise ExecutionValidationError("reduce_only must be a bool")


@dataclass(frozen=True, slots=True)
class OrderWorkflow:
    intent: OrderIntent
    status: OrderStatus = OrderStatus.READY
    venue_order_id: str | None = None
    executed_quantity: Decimal = ZERO
    average_price: Decimal | None = None
    fallback: FallbackIntent | None = None
    fallback_executed_quantity: Decimal = ZERO
    fills: tuple[FillEvidence, ...] = ()
    quarantine_reason: str | None = None
    last_observed_at_ms: int | None = None

    def __post_init__(self) -> None:
        _decimal(self.executed_quantity, "executed_quantity", allow_zero=True)
        _decimal(self.fallback_executed_quantity, "fallback_executed_quantity", allow_zero=True)
        if not isinstance(self.fills, tuple) or not all(isinstance(fill, FillEvidence) for fill in self.fills):
            raise ExecutionValidationError("fills must be a tuple of FillEvidence")
        if self.executed_quantity > self.intent.quantity:
            raise ExecutionValidationError("executed quantity cannot exceed the limit order quantity")
        if self.fallback is not None and self.fallback.quantity <= ZERO:
            raise ExecutionValidationError("fallback quantity must be positive")
        if self.fallback_executed_quantity > (
            self.fallback.quantity if self.fallback is not None else ZERO
        ):
            raise ExecutionValidationError("fallback executed quantity exceeds fallback request")
        if self.status is OrderStatus.QUARANTINED and not self.quarantine_reason:
            raise ExecutionValidationError("quarantined workflows require a reason")
        if self.last_observed_at_ms is not None:
            _timestamp(self.last_observed_at_ms, "last_observed_at_ms")


@dataclass(frozen=True, slots=True)
class SubmitLimit:
    intent: OrderIntent


@dataclass(frozen=True, slots=True)
class CancelOrder:
    client_order_id: str
    venue_order_id: str | None
    symbol: str
    requested_at_ms: int


@dataclass(frozen=True, slots=True)
class SubmitMarket:
    intent: FallbackIntent


OrderCommand: TypeAlias = SubmitLimit | CancelOrder | SubmitMarket


@dataclass(frozen=True, slots=True)
class Transition:
    workflow: OrderWorkflow
    command: OrderCommand | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class DispatchResult:
    status: str
    reason: str
    command_type: str


class ExecutionPort(Protocol):
    """Adapter contract. No venue adapter is included in this package."""

    def dispatch(self, command: OrderCommand) -> DispatchResult: ...


class NoopExecutionPort:
    """Default port. It never sends an order and reports every command blocked."""

    def dispatch(self, command: OrderCommand) -> DispatchResult:
        return DispatchResult(
            status="blocked",
            reason="execution_port_not_configured",
            command_type=type(command).__name__,
        )


def begin_limit(
    workflow: OrderWorkflow,
    *,
    execution_enabled: bool = False,
    allow_increase: bool = False,
) -> Transition:
    """Create a limit submission command; dispatch remains a separate operation."""
    if workflow.status is not OrderStatus.READY:
        raise InvalidTransitionError("only a ready workflow can begin limit submission")
    if not execution_enabled:
        blocked = replace(workflow, status=OrderStatus.BLOCKED)
        return Transition(blocked, reason="execution_disabled")
    if not workflow.intent.reduce_only and not allow_increase:
        blocked = replace(workflow, status=OrderStatus.BLOCKED)
        return Transition(blocked, reason="risk_gate_denied_increase")
    submitting = replace(workflow, status=OrderStatus.LIMIT_SUBMITTING)
    return Transition(submitting, SubmitLimit(workflow.intent))


def _quarantine(workflow: OrderWorkflow, observation: OrderObservation, reason: str) -> Transition:
    return Transition(
        replace(
            workflow,
            status=OrderStatus.QUARANTINED,
            quarantine_reason=reason,
            last_observed_at_ms=observation.observed_at_ms,
        ),
        reason=reason,
    )


def _validate_cumulative_fill(
    workflow: OrderWorkflow, observation: OrderObservation
) -> str | None:
    if observation.executed_quantity < workflow.executed_quantity:
        return "executed_quantity_regressed"
    if observation.executed_quantity > workflow.intent.quantity:
        return "executed_quantity_exceeds_order"
    return None


def _fill_evidence_error(workflow: OrderWorkflow, observation: OrderObservation) -> str | None:
    if not observation.fills:
        if observation.executed_quantity > workflow.executed_quantity:
            return "fill_evidence_missing"
        return None
    new_quantity = sum((fill.quantity for fill in observation.fills), ZERO)
    expected_delta = observation.executed_quantity - workflow.executed_quantity
    # Adapters may return either the new fills since the previous poll or a
    # complete cumulative fill list. Both are valid when the quantity agrees.
    if new_quantity not in {expected_delta, observation.executed_quantity}:
        return "fill_evidence_quantity_mismatch"
    return None


def _merge_fills(workflow: OrderWorkflow, observation: OrderObservation) -> tuple[FillEvidence, ...]:
    known = {fill.fill_id: fill for fill in workflow.fills}
    for fill in observation.fills:
        known[fill.fill_id] = fill
    return tuple(known.values())


def apply_limit_observation(
    workflow: OrderWorkflow, observation: OrderObservation
) -> Transition:
    """Apply submit/poll evidence. Unknown acknowledgements quarantine immediately."""
    if workflow.status not in {OrderStatus.LIMIT_SUBMITTING, OrderStatus.LIMIT_OPEN, OrderStatus.LIMIT_PARTIALLY_FILLED}:
        raise InvalidTransitionError("limit evidence is not valid for this workflow state")
    if observation.status is ObservationStatus.UNKNOWN:
        return _quarantine(workflow, observation, observation.reason or "limit_order_status_unknown")
    invalid_fill = _validate_cumulative_fill(workflow, observation)
    if invalid_fill:
        return _quarantine(workflow, observation, invalid_fill)
    evidence_error = _fill_evidence_error(workflow, observation)
    if evidence_error:
        return _quarantine(workflow, observation, evidence_error)
    common = {
        "venue_order_id": observation.venue_order_id or workflow.venue_order_id,
        "executed_quantity": observation.executed_quantity,
        "average_price": observation.average_price or workflow.average_price,
        "fills": _merge_fills(workflow, observation),
        "last_observed_at_ms": observation.observed_at_ms,
    }
    if observation.status is ObservationStatus.FILLED:
        if observation.executed_quantity != workflow.intent.quantity:
            return _quarantine(workflow, observation, "filled_quantity_does_not_match_request")
        return Transition(replace(workflow, status=OrderStatus.FILLED, **common))
    if observation.status is ObservationStatus.PARTIALLY_FILLED:
        return Transition(replace(workflow, status=OrderStatus.LIMIT_PARTIALLY_FILLED, **common))
    if observation.status is ObservationStatus.OPEN:
        return Transition(replace(workflow, status=OrderStatus.LIMIT_OPEN, **common))
    if observation.status is ObservationStatus.PENDING:
        return Transition(replace(workflow, **common), reason="limit_submission_pending")
    if observation.status is ObservationStatus.REJECTED:
        if observation.executed_quantity > ZERO:
            return _quarantine(workflow, observation, "rejected_order_has_fills")
        return Transition(replace(workflow, status=OrderStatus.REJECTED, **common))
    if observation.status is ObservationStatus.CANCELLED:
        # A cancel received outside our timeout path needs reconciliation before retrying.
        return _quarantine(workflow, observation, "limit_cancelled_without_workflow_cancel")
    return _quarantine(workflow, observation, observation.reason or "limit_order_status_pending")


def request_timeout_cancel(workflow: OrderWorkflow, *, now_ms: int) -> Transition:
    """Produce a cancel command only after the configured limit timeout."""
    _timestamp(now_ms, "now_ms")
    if workflow.status not in {OrderStatus.LIMIT_OPEN, OrderStatus.LIMIT_PARTIALLY_FILLED}:
        raise InvalidTransitionError("only a working limit order can be cancelled on timeout")
    if now_ms < workflow.intent.timeout_at_ms:
        raise InvalidTransitionError("limit order has not reached its timeout")
    cancelling = replace(workflow, status=OrderStatus.CANCEL_REQUESTED)
    command = CancelOrder(
        client_order_id=workflow.intent.client_order_id,
        venue_order_id=workflow.venue_order_id,
        symbol=workflow.intent.symbol,
        requested_at_ms=now_ms,
    )
    return Transition(cancelling, command)


def _fallback_quantity(intent: OrderIntent, remaining: Decimal) -> Decimal:
    intended = remaining * FALLBACK_FRACTION
    lots = (intended / intent.quantity_step).to_integral_value(rounding=ROUND_FLOOR)
    return lots * intent.quantity_step


def _fallback_client_id(parent: str) -> str:
    suffix = ":m25"
    if len(parent) + len(suffix) <= 64:
        return parent + suffix
    # Keep the relationship visible while staying within the venue client ID
    # limit. The parent ID remains separately recorded in FallbackIntent.
    return parent[: 64 - len(suffix)] + suffix


def apply_cancel_observation(
    workflow: OrderWorkflow, observation: OrderObservation
) -> Transition:
    """Only confirmed cancellation can produce the single 25% market fallback."""
    if workflow.status is not OrderStatus.CANCEL_REQUESTED:
        raise InvalidTransitionError("cancel evidence requires a cancel-requested workflow")
    if observation.status is ObservationStatus.UNKNOWN:
        return _quarantine(workflow, observation, observation.reason or "cancel_result_unknown")
    invalid_fill = _validate_cumulative_fill(workflow, observation)
    if invalid_fill:
        return _quarantine(workflow, observation, invalid_fill)
    evidence_error = _fill_evidence_error(workflow, observation)
    if evidence_error:
        return _quarantine(workflow, observation, evidence_error)
    common = {
        "venue_order_id": observation.venue_order_id or workflow.venue_order_id,
        "executed_quantity": observation.executed_quantity,
        "average_price": observation.average_price or workflow.average_price,
        "fills": _merge_fills(workflow, observation),
        "last_observed_at_ms": observation.observed_at_ms,
    }
    if observation.status is ObservationStatus.PENDING or observation.status is ObservationStatus.OPEN:
        return Transition(replace(workflow, **common), reason="cancel_not_confirmed")
    if observation.status is ObservationStatus.FILLED:
        if observation.executed_quantity != workflow.intent.quantity:
            return _quarantine(workflow, observation, "filled_quantity_does_not_match_request")
        return Transition(replace(workflow, status=OrderStatus.FILLED, **common))
    if observation.status is ObservationStatus.REJECTED:
        return _quarantine(workflow, observation, "cancel_rejected_order_may_still_be_open")
    if observation.status is not ObservationStatus.CANCELLED:
        return _quarantine(workflow, observation, observation.reason or "cancel_result_unresolved")

    remaining = workflow.intent.quantity - observation.executed_quantity
    if remaining == ZERO:
        return Transition(replace(workflow, status=OrderStatus.FILLED, **common))
    fallback_qty = _fallback_quantity(workflow.intent, remaining)
    if fallback_qty == ZERO:
        return Transition(
            replace(workflow, status=OrderStatus.CANCELLED, **common),
            reason="fallback_below_quantity_step",
        )
    fallback = FallbackIntent(
        client_order_id=_fallback_client_id(workflow.intent.client_order_id),
        parent_order_id=workflow.intent.client_order_id,
        symbol=workflow.intent.symbol,
        side=workflow.intent.side,
        quantity=fallback_qty,
        reduce_only=workflow.intent.reduce_only,
        created_at_ms=observation.observed_at_ms,
    )
    next_workflow = replace(
        workflow,
        status=OrderStatus.FALLBACK_SUBMITTING,
        fallback=fallback,
        **common,
    )
    return Transition(next_workflow, SubmitMarket(fallback))


def apply_market_observation(
    workflow: OrderWorkflow, observation: OrderObservation
) -> Transition:
    """Apply the one market fallback result. Ambiguity quarantines the workflow."""
    if workflow.status not in {OrderStatus.FALLBACK_SUBMITTING, OrderStatus.FALLBACK_OPEN}:
        raise InvalidTransitionError("market evidence requires a pending fallback")
    if observation.status is ObservationStatus.UNKNOWN:
        return _quarantine(workflow, observation, observation.reason or "market_fallback_status_unknown")
    if observation.fills and sum((fill.quantity for fill in observation.fills), ZERO) != observation.executed_quantity:
        return _quarantine(workflow, observation, "fallback_fill_evidence_quantity_mismatch")
    if observation.executed_quantity > ZERO and not observation.fills:
        return _quarantine(workflow, observation, "fallback_fill_evidence_missing")
    if observation.executed_quantity > (workflow.fallback.quantity if workflow.fallback else ZERO):
        return _quarantine(workflow, observation, "fallback_fill_exceeds_requested_quantity")
    if observation.status is ObservationStatus.FILLED:
        if workflow.fallback is None or observation.executed_quantity != workflow.fallback.quantity:
            return _quarantine(workflow, observation, "fallback_fill_does_not_match_request")
        return Transition(
            replace(
                workflow,
                status=OrderStatus.FILLED,
                fallback_executed_quantity=observation.executed_quantity,
                fills=_merge_fills(workflow, observation),
                last_observed_at_ms=observation.observed_at_ms,
            )
        )
    if observation.status is ObservationStatus.PARTIALLY_FILLED:
        # No automatic second market order. Keep the remaining quantity visible and terminal.
        return Transition(
            replace(
                workflow,
                status=OrderStatus.CANCELLED,
                fallback_executed_quantity=observation.executed_quantity,
                last_observed_at_ms=observation.observed_at_ms,
            ),
            reason="fallback_partially_filled_no_retry",
        )
    if observation.status in {ObservationStatus.REJECTED, ObservationStatus.CANCELLED}:
        return Transition(
            replace(workflow, status=OrderStatus.CANCELLED, last_observed_at_ms=observation.observed_at_ms),
            reason=f"fallback_{observation.status.value}",
        )
    return Transition(
        replace(workflow, status=OrderStatus.FALLBACK_OPEN, last_observed_at_ms=observation.observed_at_ms),
        reason="fallback_still_open",
    )
