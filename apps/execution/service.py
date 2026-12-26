"""Compose the pure execution workflow with an explicitly injected port.

Workflow persistence is optional for tests and dry-run use. Automated
execution must provide a durable store so the service can recover client order
IDs and reconcile them with the venue after process restarts.
"""

from __future__ import annotations

import inspect
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from packages.execution import (
    CancelOrder,
    DispatchResult,
    ExecutionPort,
    FallbackIntent,
    FillEvidence,
    NoopExecutionPort,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    OrderWorkflow,
    SubmitMarket,
    Transition,
    apply_cancel_observation,
    apply_limit_observation,
    apply_market_observation,
    begin_limit,
    request_timeout_cancel,
)


# A market fallback is deliberately bounded.  If the venue keeps returning an
# open state beyond this window, the workflow is quarantined so later cycles
# cannot add exposure while its final state is unknown.
FALLBACK_TIMEOUT_MS = 60_000


@dataclass(frozen=True, slots=True)
class ServiceResult:
    transition: Transition
    dispatch: DispatchResult | None = None


class WorkflowStore(Protocol):
    def load_all(self) -> tuple[OrderWorkflow, ...]: ...

    def create(self, workflow: OrderWorkflow) -> bool: ...

    def save(self, workflow: OrderWorkflow) -> None: ...


def _fill_payload(fill: FillEvidence) -> dict[str, Any]:
    return {
        "fill_id": fill.fill_id,
        "quantity": str(fill.quantity),
        "expected_price": str(fill.expected_price),
        "actual_price": str(fill.actual_price),
        "fee": str(fill.fee),
        "funding_fee": str(fill.funding_fee),
        "realized_pnl": str(fill.realized_pnl),
        "occurred_at_ms": fill.occurred_at_ms,
    }


def _workflow_payload(workflow: OrderWorkflow) -> dict[str, Any]:
    intent = workflow.intent
    fallback = workflow.fallback
    return {
        "intent": {
            "client_order_id": intent.client_order_id,
            "symbol": intent.symbol,
            "side": intent.side,
            "quantity": str(intent.quantity),
            "quantity_step": str(intent.quantity_step),
            "limit_price": str(intent.limit_price),
            "created_at_ms": intent.created_at_ms,
            "timeout_at_ms": intent.timeout_at_ms,
            "reduce_only": intent.reduce_only,
            "strategy_id": intent.strategy_id,
        },
        "status": workflow.status.value,
        "venue_order_id": workflow.venue_order_id,
        "executed_quantity": str(workflow.executed_quantity),
        "average_price": str(workflow.average_price) if workflow.average_price is not None else None,
        "fallback": None if fallback is None else {
            "client_order_id": fallback.client_order_id,
            "parent_order_id": fallback.parent_order_id,
            "symbol": fallback.symbol,
            "side": fallback.side,
            "quantity": str(fallback.quantity),
            "reduce_only": fallback.reduce_only,
            "created_at_ms": fallback.created_at_ms,
        },
        "fallback_blocked": workflow.fallback_blocked,
        "fallback_executed_quantity": str(workflow.fallback_executed_quantity),
        "fallback_fills": [_fill_payload(fill) for fill in workflow.fallback_fills],
        "fills": [_fill_payload(fill) for fill in workflow.fills],
        "quarantine_reason": workflow.quarantine_reason,
        "last_observed_at_ms": workflow.last_observed_at_ms,
    }


def _workflow_from_payload(payload: dict[str, Any]) -> OrderWorkflow:
    raw_intent = payload["intent"]
    intent = OrderIntent(
        client_order_id=raw_intent["client_order_id"],
        symbol=raw_intent["symbol"],
        side=raw_intent["side"],
        quantity=Decimal(raw_intent["quantity"]),
        quantity_step=Decimal(raw_intent["quantity_step"]),
        limit_price=Decimal(raw_intent["limit_price"]),
        created_at_ms=raw_intent["created_at_ms"],
        timeout_at_ms=raw_intent["timeout_at_ms"],
        reduce_only=raw_intent["reduce_only"],
        strategy_id=raw_intent["strategy_id"],
    )
    raw_fallback = payload["fallback"]
    fallback = None if raw_fallback is None else FallbackIntent(
        client_order_id=raw_fallback["client_order_id"],
        parent_order_id=raw_fallback["parent_order_id"],
        symbol=raw_fallback["symbol"],
        side=raw_fallback["side"],
        quantity=Decimal(raw_fallback["quantity"]),
        reduce_only=raw_fallback["reduce_only"],
        created_at_ms=raw_fallback["created_at_ms"],
    )
    def parse_fills(items: list[dict[str, Any]]) -> tuple[FillEvidence, ...]:
        return tuple(FillEvidence(
            fill_id=item["fill_id"],
            quantity=Decimal(item["quantity"]),
            expected_price=Decimal(item["expected_price"]),
            actual_price=Decimal(item["actual_price"]),
            fee=Decimal(item["fee"]),
            funding_fee=Decimal(item["funding_fee"]),
            realized_pnl=Decimal(item["realized_pnl"]),
            occurred_at_ms=item["occurred_at_ms"],
        ) for item in items)

    fills = parse_fills(payload["fills"])
    # Older durable rows predate the dedicated fallback evidence field. An
    # active fallback with cumulative fills cannot be reconstructed safely
    # from the aggregate list because limit and fallback fills are mixed, so
    # refuse to restore that row instead of silently losing evidence.
    if "fallback_fills" not in payload and Decimal(payload["fallback_executed_quantity"]) > 0:
        raise ValueError("stored fallback workflow lacks fallback fill evidence")
    fallback_fills = parse_fills(payload.get("fallback_fills", []))
    return OrderWorkflow(
        intent=intent,
        status=OrderStatus(payload["status"]),
        venue_order_id=payload["venue_order_id"],
        executed_quantity=Decimal(payload["executed_quantity"]),
        average_price=Decimal(payload["average_price"]) if payload["average_price"] is not None else None,
        fallback=fallback,
        fallback_blocked=payload.get("fallback_blocked", False),
        fallback_executed_quantity=Decimal(payload["fallback_executed_quantity"]),
        fallback_fills=fallback_fills,
        fills=fills,
        quarantine_reason=payload["quarantine_reason"],
        last_observed_at_ms=payload["last_observed_at_ms"],
    )


class SQLiteWorkflowStore:
    """Durable latest workflow state plus immutable transition snapshots."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.durable = self.path != ":memory:"
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock, self._connection:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS execution_workflows (
                    client_order_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )"""
            )
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS execution_workflow_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_order_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    recorded_at_ms INTEGER NOT NULL,
                    UNIQUE(client_order_id, version)
                )"""
            )
            self._connection.executescript(
                """CREATE TRIGGER IF NOT EXISTS execution_workflow_events_no_update
                    BEFORE UPDATE ON execution_workflow_events BEGIN
                        SELECT RAISE(ABORT, 'execution workflow events are immutable');
                    END;
                    CREATE TRIGGER IF NOT EXISTS execution_workflow_events_no_delete
                    BEFORE DELETE ON execution_workflow_events BEGIN
                        SELECT RAISE(ABORT, 'execution workflow events are immutable');
                    END;"""
            )

    def contains(self, client_order_id: str) -> bool:
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM execution_workflows WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone() is not None

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def load_all(self) -> tuple[OrderWorkflow, ...]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload,payload_hash FROM execution_workflows ORDER BY client_order_id"
            ).fetchall()
        workflows = []
        for row in rows:
            payload = row["payload"]
            if hashlib.sha256(payload.encode("utf-8")).hexdigest() != row["payload_hash"]:
                raise ValueError("stored execution workflow failed hash verification")
            workflows.append(_workflow_from_payload(json.loads(payload)))
        return tuple(workflows)

    @staticmethod
    def _record(workflow: OrderWorkflow) -> tuple[str, str, str, int]:
        value = _workflow_payload(workflow)
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        now_ms = time.time_ns() // 1_000_000
        return workflow.intent.client_order_id, payload, digest, now_ms

    def create(self, workflow: OrderWorkflow) -> bool:
        # 唯一键决定哪个进程可以派发。首个事件写入失败时，初始工作流也须回滚。
        record = self._record(workflow)
        with self._lock, self._connection:
            inserted = self._connection.execute(
                """INSERT INTO execution_workflows(client_order_id,version,payload,payload_hash,updated_at_ms)
                   VALUES(?,1,?,?,?) ON CONFLICT(client_order_id) DO NOTHING""",
                record,
            )
            if inserted.rowcount != 1:
                return False
            self._connection.execute(
                """INSERT INTO execution_workflow_events(client_order_id,version,payload,payload_hash,recorded_at_ms)
                   VALUES(?,1,?,?,?)""",
                record,
            )
        return True

    def save(self, workflow: OrderWorkflow) -> None:
        client_order_id, payload, digest, now_ms = self._record(workflow)
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT version,payload FROM execution_workflows WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            if row is not None and row["payload"] == payload:
                return
            version = 1 if row is None else int(row["version"]) + 1
            self._connection.execute(
                "INSERT INTO execution_workflow_events(client_order_id,version,payload,payload_hash,recorded_at_ms) VALUES(?,?,?,?,?)",
                (client_order_id, version, payload, digest, now_ms),
            )
            self._connection.execute(
                """INSERT INTO execution_workflows(client_order_id,version,payload,payload_hash,updated_at_ms)
                   VALUES(?,?,?,?,?) ON CONFLICT(client_order_id) DO UPDATE SET
                   version=excluded.version,payload=excluded.payload,payload_hash=excluded.payload_hash,
                   updated_at_ms=excluded.updated_at_ms""",
                (client_order_id, version, payload, digest, now_ms),
            )


class ExecutionService:
    """Deterministic workflow registry with explicit, injectable dispatch."""

    def __init__(
        self,
        *,
        port: ExecutionPort | None = None,
        execution_enabled: bool = False,
        allow_increase: bool = False,
        store: WorkflowStore | None = None,
    ) -> None:
        if execution_enabled and not bool(getattr(store, "durable", False)):
            raise ValueError("enabled execution requires a durable workflow store")
        self._port = port or NoopExecutionPort()
        self._execution_enabled = execution_enabled
        self._allow_increase = allow_increase
        self._store = store
        self._start_lock = threading.Lock()
        restored = store.load_all() if store is not None else ()
        self._workflows = {workflow.intent.client_order_id: workflow for workflow in restored}
        if len(self._workflows) != len(restored):
            raise ValueError("workflow store returned duplicate client_order_id values")

    @property
    def workflows(self) -> tuple[OrderWorkflow, ...]:
        return tuple(self._workflows.values())

    def _fallback_allowed(self, workflow: OrderWorkflow) -> bool:
        return (
            self._execution_enabled
            and not workflow.fallback_blocked
            and (workflow.intent.reduce_only or self._allow_increase)
        )

    def _dispatch(self, transition: Transition) -> ServiceResult:
        if transition.command is None:
            return ServiceResult(transition)
        # Permission can be revoked while the submission intent is being saved.
        if isinstance(transition.command, SubmitMarket) and not self._fallback_allowed(
            transition.workflow
        ):
            cancelled = replace(
                transition.workflow, status=OrderStatus.CANCELLED, fallback=None, fallback_blocked=True
            )
            self._save(cancelled)
            return ServiceResult(Transition(cancelled, reason="fallback_blocked"))
        try:
            dispatch = self._port.dispatch(transition.command)
        except Exception as exc:
            quarantined = self._quarantine(transition.workflow, f"dispatch_failed:{type(exc).__name__}")
            return ServiceResult(
                Transition(quarantined, reason=quarantined.quarantine_reason),
                DispatchResult("unknown", "dispatch_failed", type(transition.command).__name__),
            )

        known_statuses = {"submitted", "cancel_requested", "blocked", "rejected", "unknown", "timeout", "network_error"}
        if dispatch.status not in known_statuses:
            quarantined = self._quarantine(transition.workflow, f"dispatch_unrecognized_status:{dispatch.status}")
            transition = Transition(quarantined, reason=quarantined.quarantine_reason)
        elif dispatch.status in {"unknown", "timeout", "network_error"}:
            quarantined = self._quarantine(transition.workflow, f"dispatch_{dispatch.status}")
            transition = Transition(quarantined, reason=quarantined.quarantine_reason)
        elif dispatch.status == "blocked":
            if isinstance(transition.command, CancelOrder):
                quarantined = self._quarantine(transition.workflow, "cancel_dispatch_blocked")
                transition = Transition(quarantined, reason=quarantined.quarantine_reason)
            else:
                workflow = replace(transition.workflow, status=OrderStatus.BLOCKED)
                transition = Transition(workflow, reason=dispatch.reason)
        elif dispatch.status == "rejected":
            if isinstance(transition.command, CancelOrder):
                quarantined = self._quarantine(transition.workflow, "cancel_dispatch_rejected")
                transition = Transition(quarantined, reason=quarantined.quarantine_reason)
            else:
                workflow = replace(transition.workflow, status=OrderStatus.REJECTED)
                transition = Transition(workflow, reason=dispatch.reason)
        self._save(transition.workflow)
        return ServiceResult(transition, dispatch)

    def _quarantine(self, workflow: OrderWorkflow, reason: str, *, now_ms: int | None = None) -> OrderWorkflow:
        quarantined = replace(
            workflow,
            status=OrderStatus.QUARANTINED,
            quarantine_reason=reason,
            last_observed_at_ms=now_ms if now_ms is not None else workflow.last_observed_at_ms,
        )
        self._save(quarantined)
        return quarantined

    def _observe(self, workflow: OrderWorkflow, *, now_ms: int) -> OrderObservation | None:
        observer = getattr(self._port, "observe_order", None)
        if not callable(observer):
            self._quarantine(workflow, "order_observer_not_configured", now_ms=now_ms)
            return None

        if workflow.status in {OrderStatus.FALLBACK_SUBMITTING, OrderStatus.FALLBACK_OPEN}:
            if workflow.fallback is None:
                self._quarantine(workflow, "fallback_order_identity_unknown", now_ms=now_ms)
                return None
            client_order_id = workflow.fallback.client_order_id
            venue_order_id = None
            expected_price = workflow.intent.limit_price
        else:
            client_order_id = workflow.intent.client_order_id
            venue_order_id = workflow.venue_order_id
            expected_price = workflow.intent.limit_price

        try:
            observation = observer(
                symbol=workflow.intent.symbol,
                client_order_id=client_order_id,
                venue_order_id=venue_order_id,
                observed_at_ms=now_ms,
                expected_price=expected_price,
            )
            if inspect.isawaitable(observation):
                close = getattr(observation, "close", None)
                if callable(close):
                    close()
                self._quarantine(workflow, "async_order_observation_unsupported", now_ms=now_ms)
                return None
        except Exception as exc:
            self._quarantine(workflow, f"order_observation_failed:{type(exc).__name__}", now_ms=now_ms)
            return None

        if not isinstance(observation, OrderObservation):
            self._quarantine(workflow, "invalid_order_observation", now_ms=now_ms)
            return None
        if observation.observed_at_ms > now_ms:
            self._quarantine(workflow, "order_observation_from_future", now_ms=now_ms)
            return None
        return observation

    def _save(self, workflow: OrderWorkflow) -> None:
        self._workflows[workflow.intent.client_order_id] = workflow
        if self._store is not None:
            self._store.save(workflow)

    def start(self, intent: OrderIntent) -> ServiceResult:
        transition = begin_limit(
            OrderWorkflow(intent),
            execution_enabled=self._execution_enabled,
            allow_increase=self._allow_increase,
        )
        with self._start_lock:
            if intent.client_order_id in self._workflows or (
                self._store is not None and not self._store.create(transition.workflow)
            ):
                raise ValueError(f"duplicate client_order_id: {intent.client_order_id}")
            self._workflows[intent.client_order_id] = transition.workflow
        return self._dispatch(transition)

    def _get(self, client_order_id: str) -> OrderWorkflow:
        try:
            return self._workflows[client_order_id]
        except KeyError as exc:
            raise KeyError(f"unknown client_order_id: {client_order_id}") from exc

    def observe_limit(self, client_order_id: str, observation: OrderObservation) -> ServiceResult:
        transition = apply_limit_observation(self._get(client_order_id), observation)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def timeout(self, client_order_id: str, *, now_ms: int) -> ServiceResult:
        workflow = self._get(client_order_id)
        # 待命时保留交易所最后确认的状态，不能记录或发送尚未获准的撤单。
        if not self._execution_enabled:
            return ServiceResult(Transition(workflow, reason="execution_disabled"))
        transition = request_timeout_cancel(workflow, now_ms=now_ms)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def observe_cancel(self, client_order_id: str, observation: OrderObservation) -> ServiceResult:
        workflow = self._get(client_order_id)
        # Check current permissions before saving any fallback submission intent.
        if not self._fallback_allowed(workflow):
            workflow = replace(workflow, fallback_blocked=True)
        transition = apply_cancel_observation(workflow, observation)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def observe_market(self, client_order_id: str, observation: OrderObservation) -> ServiceResult:
        transition = apply_market_observation(self._get(client_order_id), observation)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def advance(self, client_order_id: str, *, now_ms: int) -> ServiceResult:
        """Poll and advance one order by at most one bounded workflow step.

        This method makes one synchronous status query at most and never
        sleeps or retries in a loop. A timed out or unknown query is quarantined.
        A timeout poll that confirms the limit order is working requests one
        cancellation. The following call observes that cancellation and may
        dispatch the single 25 percent market fallback.
        """
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
            raise ValueError("now_ms must be a non-negative integer")
        workflow = self._get(client_order_id)
        pollable = {
            OrderStatus.LIMIT_SUBMITTING,
            OrderStatus.LIMIT_OPEN,
            OrderStatus.LIMIT_PARTIALLY_FILLED,
            OrderStatus.CANCEL_REQUESTED,
            OrderStatus.FALLBACK_SUBMITTING,
            OrderStatus.FALLBACK_OPEN,
        }
        if workflow.status not in pollable:
            return ServiceResult(Transition(workflow, reason="workflow_not_pollable"))

        if (
            workflow.status is OrderStatus.FALLBACK_OPEN
            and workflow.fallback is not None
            and now_ms >= workflow.fallback.created_at_ms + FALLBACK_TIMEOUT_MS
        ):
            quarantined = self._quarantine(
                workflow,
                "fallback_order_timeout",
                now_ms=now_ms,
            )
            return ServiceResult(Transition(quarantined, reason=quarantined.quarantine_reason))

        observation = self._observe(workflow, now_ms=now_ms)
        current = self._get(client_order_id)
        if observation is None:
            return ServiceResult(Transition(current, reason=current.quarantine_reason))

        if workflow.status is OrderStatus.CANCEL_REQUESTED:
            return self.observe_cancel(client_order_id, observation)
        if workflow.status in {OrderStatus.FALLBACK_SUBMITTING, OrderStatus.FALLBACK_OPEN}:
            transition = apply_market_observation(workflow, observation)
        else:
            transition = apply_limit_observation(current, observation)
        self._save(transition.workflow)

        if transition.workflow.status is OrderStatus.QUARANTINED:
            return ServiceResult(transition)

        if transition.workflow.status in {OrderStatus.LIMIT_OPEN, OrderStatus.LIMIT_PARTIALLY_FILLED}:
            if now_ms >= workflow.intent.timeout_at_ms:
                return self.timeout(client_order_id, now_ms=now_ms)

        if workflow.status is OrderStatus.LIMIT_SUBMITTING and observation.status.value == "pending":
            if now_ms >= workflow.intent.timeout_at_ms:
                quarantined = self._quarantine(
                    transition.workflow,
                    "limit_submission_unresolved_at_timeout",
                    now_ms=now_ms,
                )
                return ServiceResult(Transition(quarantined, reason=quarantined.quarantine_reason))

        return self._dispatch(transition)

    def stop_increase(self) -> None:
        """Freeze future opening submissions while retaining reduce-only paths."""
        self._allow_increase = False
        # A restart before the cancellation response must not re-enable a
        # fallback on a previously frozen order. Keep polling any order that
        # has already reached the venue, including an outstanding market order.
        pending_limit = {
            OrderStatus.LIMIT_SUBMITTING,
            OrderStatus.LIMIT_OPEN,
            OrderStatus.LIMIT_PARTIALLY_FILLED,
            OrderStatus.CANCEL_REQUESTED,
        }
        for workflow in self.workflows:
            if (
                workflow.status in pending_limit
                and not workflow.intent.reduce_only
                and not workflow.fallback_blocked
            ):
                self._save(replace(workflow, fallback_blocked=True))

    def blocked(self) -> bool:
        return not self._execution_enabled

    def has_open_work(self) -> bool:
        terminal = {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.BLOCKED, OrderStatus.QUARANTINED}
        return any(workflow.status not in terminal for workflow in self._workflows.values())
