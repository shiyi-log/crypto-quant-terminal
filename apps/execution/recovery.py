"""Read-only recovery reconciliation for durable execution workflows."""
from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from decimal import Decimal
from itertools import groupby
from operator import itemgetter
from typing import Any

from packages.domain import Account
from packages.execution import ObservationStatus, OrderObservation, OrderStatus, OrderWorkflow
from .service import WorkflowStore

MAX_EVIDENCE_AGE_MS = 60_000
_EPSILON = Decimal("0.00000001")


def _complete_fills(workflow: OrderWorkflow) -> bool:
    # 汇总记录含回退成交，先逐笔扣除回退明细，再分别核对两笔订单的累计数量。
    primary = {fill.fill_id: fill for fill in workflow.fills}
    if len(primary) != len(workflow.fills):
        return False
    for fill in workflow.fallback_fills:
        if primary.pop(fill.fill_id, None) != fill:
            return False
    return (
        sum(fill.quantity for fill in primary.values()) == workflow.executed_quantity
        and sum(fill.quantity for fill in workflow.fallback_fills) == workflow.fallback_executed_quantity
    )


def _unique_fills(workflows: tuple[OrderWorkflow, ...]) -> bool:
    # 成交编号在合约内唯一。汇总明细已包含回退成交，不能再遍历 fallback_fills。
    seen: set[tuple[str, str]] = set()
    for workflow in workflows:
        for fill in workflow.fills:
            key = (workflow.intent.symbol, fill.fill_id)
            if key in seen:
                return False
            seen.add(key)
    return True


def replay_positions(
    workflows: tuple[OrderWorkflow, ...],
) -> dict[str, tuple[Decimal, Decimal]] | None:
    """按本地工作流成交重算单向净持仓。证据不全或顺序有歧义时返回未知。"""
    if not _unique_fills(workflows) or not all(_complete_fills(workflow) for workflow in workflows):
        return None
    expected: dict[str, tuple[Decimal, Decimal]] = {}
    # fills 已包含回退成交。按时间和合约归组，成交编号不代表撮合顺序。
    fills = sorted(
        (f.occurred_at_ms, w.intent.symbol, w.intent.side, f.quantity, f.actual_price)
        for w in workflows for f in w.fills
    )
    for (_, symbol), group in groupby(fills, key=itemgetter(0, 1)):
        rows = [(side, qty, price) for _, _, side, qty, price in group]
        side, _, price = rows[0]
        if any(direction != side for direction, _, _ in rows):
            return None
        direction = 1 if side == "BUY" else -1
        signed = direction * sum(qty for _, qty, _ in rows)
        previous, average = expected.get(symbol, (Decimal(0), Decimal(0)))
        quantity = previous + signed
        if quantity == 0:
            expected.pop(symbol)
            continue
        if previous * quantity < 0:
            # 同毫秒反手时，若成交价不同，无法确定哪部分成交建立了新仓。
            if any(cost != price for _, _, cost in rows):
                return None
            average = price
        elif previous * signed >= 0:
            value = direction * sum(qty * cost for _, qty, cost in rows)
            average = (previous * average + value) / quantity
        # 部分减仓沿用原开仓均价。
        expected[symbol] = quantity, average
    return expected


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

    def _fresh(self, observed_at_ms: int | None, now_ms: int) -> bool:
        return observed_at_ms is not None and 0 <= now_ms - observed_at_ms <= self._max_age

    def _observe(self, *, symbol: str, client_order_id: str, venue_order_id: str | None,
                 expected_price: Decimal | None) -> OrderObservation | None:
        observer = getattr(self._port, "observe_order", None)
        if not callable(observer):
            return None
        try:
            value = observer(symbol=symbol, client_order_id=client_order_id,
                             venue_order_id=venue_order_id, observed_at_ms=int(self._clock_ms()),
                             expected_price=expected_price)
            if inspect.isawaitable(value):
                return None
            if not isinstance(value, OrderObservation):
                return None
            if not self._fresh(value.observed_at_ms, int(self._clock_ms())):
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
        return (len(expected_map) == len(expected) and len(observed_map) == len(observed)
                and expected_map == observed_map)

    def _reconcile_order(self, workflow: OrderWorkflow, observed_times: list[int]) -> bool:
        # 恢复只认可已确认的终态。主单撤销后才能出现回退单。
        terminal = {
            OrderStatus.FILLED: ObservationStatus.FILLED,
            OrderStatus.CANCELLED: ObservationStatus.CANCELLED,
            OrderStatus.REJECTED: ObservationStatus.REJECTED,
        }.get(workflow.status)
        if terminal is None:
            return False
        primary = self._observe(
            symbol=workflow.intent.symbol,
            client_order_id=workflow.intent.client_order_id,
            venue_order_id=workflow.venue_order_id,
            expected_price=workflow.intent.limit_price,
        )
        expected_primary = ObservationStatus.CANCELLED if workflow.fallback else terminal
        if primary is None or primary.status is not expected_primary:
            return False
        if workflow.venue_order_id and primary.venue_order_id != workflow.venue_order_id:
            return False
        if (primary.executed_quantity != workflow.executed_quantity
                or sum(f.quantity for f in primary.fills) != primary.executed_quantity):
            return False
        observed_times.append(primary.observed_at_ms)
        if workflow.fallback is None:
            return not workflow.fallback_fills and self._same_fills(workflow.fills, primary.fills)
        fallback = self._observe(
            symbol=workflow.intent.symbol,
            client_order_id=workflow.fallback.client_order_id,
            venue_order_id=None,
            expected_price=workflow.intent.limit_price,
        )
        if fallback is None or fallback.status is not terminal:
            return False
        observed_times.append(fallback.observed_at_ms)
        return (fallback.executed_quantity == workflow.fallback_executed_quantity
                and sum(f.quantity for f in fallback.fills) == fallback.executed_quantity
                and self._same_fills(workflow.fallback_fills, fallback.fills)
                and self._same_fills(workflow.fills, primary.fills + fallback.fills))

    def _read_account(self) -> Account | None:
        if self._account_reader is None:
            return None
        try:
            account = self._account_reader()
            if inspect.isawaitable(account) or not isinstance(account, Account):
                return None
            if not self._fresh(account.as_of_ms, int(self._clock_ms())):
                return None
            return account
        except Exception:
            return None

    @staticmethod
    def _reconcile_positions(workflows: tuple[OrderWorkflow, ...], account: Account) -> bool:
        if account.positions is None:
            return False
        expected = replay_positions(workflows)
        if expected is None:
            return False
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

    def _matches_store(self, expected: dict[str, OrderWorkflow]) -> bool:
        try:
            stored = self.workflows
            return (len(stored) == len(expected)
                    and {w.intent.client_order_id: w for w in stored} == expected)
        except Exception:
            return False

    def reconcile_execution(self, *, client_order_ids: tuple[str, ...],
                            workflows: tuple[OrderWorkflow, ...]) -> dict[str, bool]:
        selected = tuple(workflows)
        by_id = {w.intent.client_order_id: w for w in selected}
        if (len(selected) != len(by_id) or len(client_order_ids) != len(by_id)
                or set(client_order_ids) != set(by_id) or not self._matches_store(by_id)
                or not _unique_fills(selected)):
            return {"orders_reconciled": False, "positions_reconciled": False}
        observed_times: list[int] = []
        if not all(self._reconcile_order(workflow, observed_times) for workflow in selected):
            return {"orders_reconciled": False, "positions_reconciled": False}
        account = self._read_account()
        positions_ok = account is not None and self._reconcile_positions(selected, account)
        account_time = account.as_of_ms if account is not None else None
        # 查询期间其他进程可能写入订单。复读后再计算时间，计入读库耗时。
        if not self._matches_store(by_id):
            return {"orders_reconciled": False, "positions_reconciled": False}
        try:
            finished_ms = int(self._clock_ms())
        except Exception:
            return {"orders_reconciled": False, "positions_reconciled": False}
        orders_ok = all(self._fresh(at, finished_ms) for at in observed_times)
        return {
            "orders_reconciled": orders_ok,
            "positions_reconciled": (
                orders_ok and positions_ok and self._fresh(account_time, finished_ms)
            ),
        }
