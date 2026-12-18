"""Read-only recovery reconciliation for durable execution workflows."""
from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from packages.domain import Account
from packages.execution import ObservationStatus, OrderObservation, OrderStatus, OrderWorkflow
from .service import WorkflowStore

MAX_EVIDENCE_AGE_MS = 60_000
_EPSILON = Decimal("0.00000001")


class ReconciledExecutionService:
    """Check durable order and account evidence without submitting commands."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        port: Any,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        account_reader: Callable[[], Account] | None = None,
        max_evidence_age_ms: int = MAX_EVIDENCE_AGE_MS,
    ) -> None:
        self._store = store
        self._port = port
        self._clock_ms = clock_ms
        self._account_reader = account_reader
        self._max_age = max_evidence_age_ms

    @property
    def workflows(self) -> tuple[OrderWorkflow, ...]:
        return tuple(self._store.load_all())

    def _observe(self, *, symbol: str, client_order_id: str, venue_order_id: str | None,
                 expected_price: Decimal | None, now_ms: int) -> OrderObservation | None:
        observer = getattr(self._port, "observe_order", None)
        if not callable(observer):
            return None
        try:
            value = observer(symbol=symbol, client_order_id=client_order_id,
                             venue_order_id=venue_order_id, observed_at_ms=now_ms,
                             expected_price=expected_price)
            if inspect.isawaitable(value):
                return None
            if not isinstance(value, OrderObservation):
                return None
            age = now_ms - value.observed_at_ms
            if age < 0 or age > self._max_age:
                return None
            if value.status is ObservationStatus.UNKNOWN:
                return None
            return value
        except Exception:
            return None

    @staticmethod
    def _same_fills(expected, observed) -> bool:
        expected_map = {fill.fill_id: fill for fill in expected}
        observed_map = {fill.fill_id: fill for fill in observed}
        return expected_map == observed_map

    def _reconcile_order(self, workflow: OrderWorkflow, now_ms: int) -> bool:
        if workflow.status in {OrderStatus.QUARANTINED, OrderStatus.BLOCKED}:
            return False
        primary = self._observe(
            symbol=workflow.intent.symbol,
            client_order_id=workflow.intent.client_order_id,
            venue_order_id=workflow.venue_order_id,
            expected_price=workflow.intent.limit_price,
            now_ms=now_ms,
        )
        if primary is None:
            return False
        if primary.executed_quantity != workflow.executed_quantity:
            return False
        if not self._same_fills(workflow.fills[:len(primary.fills)], primary.fills):
            return False
        if workflow.fallback is None:
            return primary.status is not ObservationStatus.UNKNOWN
        fallback = self._observe(
            symbol=workflow.intent.symbol,
            client_order_id=workflow.fallback.client_order_id,
            venue_order_id=None,
            expected_price=workflow.intent.limit_price,
            now_ms=now_ms,
        )
        if fallback is None or fallback.executed_quantity != workflow.fallback_executed_quantity:
            return False
        return self._same_fills(workflow.fallback_fills, fallback.fills)

    def _reconcile_positions(self, workflows: tuple[OrderWorkflow, ...], now_ms: int) -> bool:
        if self._account_reader is None:
            return False
        try:
            account = self._account_reader()
            if inspect.isawaitable(account) or not isinstance(account, Account):
                return False
            if account.as_of_ms is None or account.as_of_ms > now_ms or now_ms - account.as_of_ms > self._max_age:
                return False
            if account.positions is None:
                return False
        except Exception:
            return False
        expected: dict[str, tuple[Decimal, Decimal]] = {}
        for workflow in workflows:
            signed = workflow.executed_quantity + workflow.fallback_executed_quantity
            if signed == 0:
                continue
            signed = signed if workflow.intent.side == "BUY" else -signed
            total = signed
            weighted = Decimal("0")
            for fill in (*workflow.fills,):
                weighted += (fill.actual_price * fill.quantity if workflow.intent.side == "BUY"
                             else -fill.actual_price * fill.quantity)
            average = weighted / total if total else Decimal("0")
            previous = expected.get(workflow.intent.symbol)
            if previous is None:
                expected[workflow.intent.symbol] = (total, average)
            elif previous[0] + total == 0:
                expected.pop(workflow.intent.symbol)
            else:
                qty = previous[0] + total
                expected[workflow.intent.symbol] = (qty, (previous[1] * previous[0] + average * total) / qty)
        actual = {}
        for position in account.positions:
            signed = position.quantity if position.side == "long" else -position.quantity
            if position.symbol in actual:
                return False
            actual[position.symbol] = (signed, position.entry_price)
        if set(actual) != set(expected):
            return False
        for symbol, (quantity, average) in expected.items():
            actual_quantity, actual_average = actual[symbol]
            if abs(actual_quantity - quantity) > _EPSILON or abs(actual_average - average) > _EPSILON:
                return False
        return True

    def reconcile_execution(self, *, client_order_ids: tuple[str, ...],
                            workflows: tuple[OrderWorkflow, ...]) -> dict[str, bool]:
        now_ms = int(self._clock_ms())
        known = {workflow.intent.client_order_id: workflow for workflow in self.workflows}
        if set(client_order_ids) != set(known):
            return {"orders_reconciled": False, "positions_reconciled": False}
        selected = tuple(workflows)
        if any(order_id not in known or known[order_id] != workflow
               for order_id, workflow in ((w.intent.client_order_id, w) for w in selected)):
            return {"orders_reconciled": False, "positions_reconciled": False}
        orders_ok = all(self._reconcile_order(workflow, now_ms) for workflow in selected)
        positions_ok = self._reconcile_positions(selected, now_ms) if orders_ok else False
        return {"orders_reconciled": orders_ok, "positions_reconciled": positions_ok}
