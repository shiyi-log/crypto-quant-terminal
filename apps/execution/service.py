"""Compose the pure execution workflow with an explicitly injected port.

The service stores only workflow state in memory. A caller must inject an
``ExecutionPort`` and explicitly enable execution before any command can be
dispatched. The default is deliberately blocked and has no network imports.
"""

from __future__ import annotations

from dataclasses import dataclass

from packages.execution import (
    DispatchResult,
    ExecutionPort,
    NoopExecutionPort,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    OrderWorkflow,
    Transition,
    apply_cancel_observation,
    apply_limit_observation,
    apply_market_observation,
    begin_limit,
    request_timeout_cancel,
)


@dataclass(frozen=True, slots=True)
class ServiceResult:
    transition: Transition
    dispatch: DispatchResult | None = None


class ExecutionService:
    """Deterministic workflow registry with explicit, injectable dispatch."""

    def __init__(
        self,
        *,
        port: ExecutionPort | None = None,
        execution_enabled: bool = False,
        allow_increase: bool = False,
    ) -> None:
        self._port = port or NoopExecutionPort()
        self._execution_enabled = execution_enabled
        self._allow_increase = allow_increase
        self._workflows: dict[str, OrderWorkflow] = {}

    @property
    def workflows(self) -> tuple[OrderWorkflow, ...]:
        return tuple(self._workflows.values())

    def _dispatch(self, transition: Transition) -> ServiceResult:
        dispatch = self._port.dispatch(transition.command) if transition.command is not None else None
        return ServiceResult(transition, dispatch)

    def _save(self, workflow: OrderWorkflow) -> None:
        self._workflows[workflow.intent.client_order_id] = workflow

    def start(self, intent: OrderIntent) -> ServiceResult:
        if intent.client_order_id in self._workflows:
            raise ValueError(f"duplicate client_order_id: {intent.client_order_id}")
        transition = begin_limit(
            OrderWorkflow(intent),
            execution_enabled=self._execution_enabled,
            allow_increase=self._allow_increase,
        )
        self._save(transition.workflow)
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
        transition = request_timeout_cancel(self._get(client_order_id), now_ms=now_ms)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def observe_cancel(self, client_order_id: str, observation: OrderObservation) -> ServiceResult:
        transition = apply_cancel_observation(self._get(client_order_id), observation)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def observe_market(self, client_order_id: str, observation: OrderObservation) -> ServiceResult:
        transition = apply_market_observation(self._get(client_order_id), observation)
        self._save(transition.workflow)
        return self._dispatch(transition)

    def stop_increase(self) -> None:
        """Freeze future opening submissions while retaining reduce-only paths."""
        self._allow_increase = False

    def blocked(self) -> bool:
        return not self._execution_enabled

    def has_open_work(self) -> bool:
        terminal = {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.BLOCKED, OrderStatus.QUARANTINED}
        return any(workflow.status not in terminal for workflow in self._workflows.values())
