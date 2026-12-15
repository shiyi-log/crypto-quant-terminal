"""Fail-closed 15-minute strategy orchestration.

The orchestrator owns the cycle boundary only. Market, account, exchange and
storage implementations are injected so a paper run and a Demo run can share
the same strategy without sharing credentials or hidden side effects. A cycle
never opens exposure when market data, account evidence, reconciliation or
execution readiness is unknown.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from apps.api.market_provider import PublicMarketProvider
from apps.collector.service import PublicMarketCollector
from apps.execution.service import ExecutionService
from packages.domain import Account, Portfolio, Position, RiskInputs, Signal, SymbolObservation
from packages.execution import OrderIntent, OrderStatus
from packages.ledger import ImmutableEvent, Ledger, MemoryLedger
from packages.portfolio import allocate_targets
from packages.risk import evaluate_risk
from packages.signals import calculate_cross_sectional_momentum


class OrchestratorMode(StrEnum):
    DRY_RUN = "dry_run"
    PAPER = "paper"
    DEMO = "demo"


@dataclass(frozen=True, slots=True)
class MarketCycle:
    """One point-in-time market snapshot consumed by a strategy cycle."""

    observations: tuple[SymbolObservation, ...]
    as_of_ms: int
    fresh: bool
    complete: bool
    connected: bool
    source: str
    reason: str | None = None


class MarketSource(Protocol):
    async def collect(self) -> MarketCycle: ...


class AccountSource(Protocol):
    def __call__(self) -> Account | Awaitable[Account]: ...


class ChecksSource(Protocol):
    def __call__(self) -> RiskInputs | Awaitable[RiskInputs]: ...


class CheckpointStore(Protocol):
    def load(self) -> Mapping[str, Any] | None: ...

    def save(self, value: Mapping[str, Any]) -> None: ...


class MemoryCheckpointStore:
    """Small in-memory checkpoint store used by tests and one-process runs."""

    def __init__(self) -> None:
        self._value: dict[str, Any] | None = None

    def load(self) -> Mapping[str, Any] | None:
        return dict(self._value) if self._value is not None else None

    def save(self, value: Mapping[str, Any]) -> None:
        self._value = dict(value)


class SQLiteOrchestratorStore:
    """Durable cycle ledger and checkpoint for a single local runtime."""

    def __init__(self, path: str | Path, *, namespace: str = "dry_run") -> None:
        if not namespace or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in namespace):
            raise ValueError("namespace contains unsupported characters")
        self.path = str(path)
        self.namespace = namespace
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock, self._connection:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS orchestrator_checkpoints (
                    namespace TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )"""
            )
            self._connection.execute(
                """CREATE TABLE IF NOT EXISTS orchestrator_events (
                    event_id TEXT PRIMARY KEY,
                    stream TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    occurred_at_ms INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    UNIQUE(stream, idempotency_key)
                )"""
            )
            self._connection.executescript(
                """CREATE TRIGGER IF NOT EXISTS orchestrator_events_no_update
                    BEFORE UPDATE ON orchestrator_events BEGIN
                        SELECT RAISE(ABORT, 'orchestrator events are immutable');
                    END;
                    CREATE TRIGGER IF NOT EXISTS orchestrator_events_no_delete
                    BEFORE DELETE ON orchestrator_events BEGIN
                        SELECT RAISE(ABORT, 'orchestrator events are immutable');
                    END;"""
            )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def load(self) -> Mapping[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT payload FROM orchestrator_checkpoints WHERE namespace=?",
                (self.namespace,),
            ).fetchone()
        return json.loads(row["payload"]) if row is not None else None

    def save(self, value: Mapping[str, Any]) -> None:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO orchestrator_checkpoints(namespace,payload,updated_at_ms) VALUES(?,?,?) "
                "ON CONFLICT(namespace) DO UPDATE SET payload=excluded.payload, updated_at_ms=excluded.updated_at_ms",
                (self.namespace, payload, _now_ms()),
            )

    def append(self, event: ImmutableEvent) -> ImmutableEvent:
        if not isinstance(event, ImmutableEvent):
            raise TypeError("event must be an ImmutableEvent")
        record = event.as_record()
        payload = json.dumps(record["payload"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO orchestrator_events(event_id,stream,idempotency_key,kind,occurred_at_ms,payload,content_hash) VALUES(?,?,?,?,?,?,?)",
                (
                    record["event_id"], record["stream"], record["idempotency_key"],
                    record["kind"], record["occurred_at_ms"], payload, record["content_hash"],
                ),
            )
            row = self._connection.execute(
                "SELECT event_id,stream,idempotency_key,kind,occurred_at_ms,payload,content_hash "
                "FROM orchestrator_events WHERE stream=? AND idempotency_key=?",
                (event.stream, event.idempotency_key),
            ).fetchone()
            if row is None:
                raise RuntimeError("orchestrator event insert could not be read back")
            existing = ImmutableEvent.create(
                event_id=row["event_id"], stream=row["stream"], idempotency_key=row["idempotency_key"],
                kind=row["kind"], occurred_at_ms=row["occurred_at_ms"], payload=json.loads(row["payload"]),
            )
            if existing.content_hash != row["content_hash"] or existing.content_hash != event.content_hash:
                raise ValueError("orchestrator event idempotency key conflicts with stored content")
            return existing

    def events(self, stream: str) -> tuple[ImmutableEvent, ...]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT event_id,stream,idempotency_key,kind,occurred_at_ms,payload,content_hash "
                "FROM orchestrator_events WHERE stream=? ORDER BY occurred_at_ms,event_id",
                (stream,),
            ).fetchall()
        events = []
        for row in rows:
            event = ImmutableEvent.create(
                event_id=row["event_id"], stream=row["stream"], idempotency_key=row["idempotency_key"],
                kind=row["kind"], occurred_at_ms=row["occurred_at_ms"], payload=json.loads(row["payload"]),
            )
            if event.content_hash != row["content_hash"]:
                raise ValueError(f"stored orchestrator event failed hash verification: {event.event_id}")
            events.append(event)
        return tuple(events)


@dataclass(frozen=True, slots=True)
class CycleResult:
    cycle_id: str
    mode: OrchestratorMode
    status: str
    as_of_ms: int | None
    reasons: tuple[str, ...] = ()
    signals: tuple[Signal, ...] = ()
    portfolio: Portfolio | None = None
    risk_mode: str | None = None
    order_ids: tuple[str, ...] = ()
    quarantined_order_ids: tuple[str, ...] = ()
    checkpoint_version: int = 0

    @property
    def can_increase(self) -> bool:
        return (
            self.mode is not OrchestratorMode.DRY_RUN
            and self.status == "completed"
            and self.risk_mode == "normal"
            and not self.order_ids
        )


@dataclass(frozen=True, slots=True)
class _CycleContext:
    market: MarketCycle
    account: Account | None
    checks: RiskInputs
    signals: tuple[Signal, ...]
    portfolio: Portfolio | None


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _limit_price(observation: SymbolObservation, side: str) -> Decimal:
    """买单向下、卖单向上取整，兼容 0.25 等非十进制幂的报价步长。"""
    with localcontext() as context:
        context.prec = 50
        ticks, remainder = divmod(observation.price, observation.tick_size)
        if side == "SELL" and remainder:
            ticks += 1
        price = ticks * observation.tick_size
        if price <= 0:
            raise ValueError(f"limit_price_below_tick:{observation.symbol}")
        return price


def _venue_client_order_id(cycle_id: str, symbol: str, side: str) -> str:
    """Create a stable Binance-compatible ID below the 36-character limit."""
    digest = hashlib.sha256(f"{cycle_id}|{symbol}|{side}".encode("utf-8")).hexdigest()
    return f"q-{digest[:26]}"


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class CollectorMarketSource:
    """Adapt the real public collector to the orchestration contract."""

    def __init__(self, collector: PublicMarketCollector | None = None) -> None:
        self.collector = collector or PublicMarketCollector()

    async def collect(self) -> MarketCycle:
        try:
            batch = await self.collector.collect_once()
        except Exception as exc:
            return MarketCycle(
                observations=(),
                as_of_ms=_now_ms(),
                fresh=False,
                complete=False,
                connected=False,
                source="binance_usdm_public",
                reason=getattr(exc, "code", "market_collection_failed"),
            )
        observations = PublicMarketProvider._observations(batch)
        fresh = batch.universe_quality == "fresh"
        times = {item.as_of_ms for item in observations}
        aligned = len(times) == 1 and next(iter(times), -1) % (15 * 60 * 1000) == 0
        complete = fresh and bool(observations) and all(item.complete for item in observations) and aligned
        reason = None if fresh else "market_quality_not_fresh"
        if fresh and observations and not aligned:
            reason = "market_observation_timestamps_mismatch"
        return MarketCycle(
            observations=observations,
            # Strategy features are built from the last closed 15m candle.
            # Exchange server time is later than that candle and is not a
            # valid decision timestamp for the point-in-time signal contract.
            as_of_ms=max(times) if times else batch.exchange_time_ms,
            fresh=fresh,
            complete=complete,
            connected=True,
            source=batch.source,
            reason=reason,
        )


@dataclass(slots=True)
class StrategyOrchestrator:
    """Run one strategy cycle and optionally repeat it every 15 minutes."""

    market_source: MarketSource
    account_source: AccountSource | None = None
    checks_source: ChecksSource | None = None
    execution: ExecutionService | None = None
    ledger: Ledger = field(default_factory=MemoryLedger)
    checkpoint: CheckpointStore = field(default_factory=MemoryCheckpointStore)
    mode: OrchestratorMode = OrchestratorMode.DRY_RUN
    interval_seconds: int = 900
    order_timeout_seconds: int = 60
    clock_ms: Callable[[], int] = _now_ms
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _execution_recovery_required: bool = field(default=False, init=False, repr=False)
    _execution_recovery_ids: tuple[str, ...] = field(default=(), init=False, repr=False)

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0 or self.order_timeout_seconds <= 0:
            raise ValueError("interval_seconds and order_timeout_seconds must be positive")
        previous = self.checkpoint.load() or {}
        self._execution_recovery_required = bool(previous.get("execution_recovery_required"))
        self._execution_recovery_ids = tuple(str(item) for item in previous.get("execution_recovery_ids", ()))
        if self.mode in {OrchestratorMode.PAPER, OrchestratorMode.DEMO} and self.execution is None:
            # The explicit mode is allowed to start, but every cycle remains blocked
            # until a concrete paper or Demo port is injected.
            return

    def _next_cycle_id(self, as_of_ms: int) -> tuple[str, int]:
        previous = self.checkpoint.load() or {}
        version = int(previous.get("version", 0)) + 1
        return f"{self.mode.value}:{as_of_ms}:{version}", version

    def _save_checkpoint(
        self,
        *,
        cycle_id: str,
        version: int,
        result: CycleResult,
    ) -> None:
        self.checkpoint.save(
            {
                "version": version,
                "cycle_id": cycle_id,
                "as_of_ms": result.as_of_ms,
                "status": result.status,
                "order_ids": list(result.order_ids),
                "quarantined_order_ids": list(result.quarantined_order_ids),
                "execution_recovery_required": self._execution_recovery_required,
                "execution_recovery_ids": list(self._execution_recovery_ids),
            }
        )

    def _reserve_dispatch(self, *, cycle_id: str, version: int, as_of_ms: int, order_ids: tuple[str, ...]) -> None:
        """Persist client IDs before the first exchange request can leave the process."""
        self._execution_recovery_required = True
        self._execution_recovery_ids = order_ids
        self.checkpoint.save({
            "version": version,
            "cycle_id": cycle_id,
            "as_of_ms": as_of_ms,
            "status": "dispatching",
            "order_ids": list(order_ids),
            "quarantined_order_ids": list(self._quarantined()),
            "execution_recovery_required": True,
            "execution_recovery_ids": list(order_ids),
        })

    def _append_event(self, result: CycleResult) -> None:
        payload = {
            "cycle_id": result.cycle_id,
            "mode": result.mode.value,
            "status": result.status,
            "as_of_ms": result.as_of_ms,
            "reasons": list(result.reasons),
            "signals": [
                {"symbol": item.symbol, "side": item.side, "score": str(item.score), "rank": item.rank}
                for item in result.signals
            ],
            "target_count": len(result.portfolio.targets) if result.portfolio else 0,
            "risk_mode": result.risk_mode,
            "order_ids": list(result.order_ids),
            "quarantined_order_ids": list(result.quarantined_order_ids),
        }
        event = ImmutableEvent.create(
            stream=f"orchestrator:{self.mode.value}",
            idempotency_key=result.cycle_id,
            kind="strategy_cycle",
            occurred_at_ms=result.as_of_ms or self.clock_ms(),
            payload=payload,
        )
        self.ledger.append(event)

    def _quarantined(self) -> tuple[str, ...]:
        if self.execution is None:
            return ()
        return tuple(
            workflow.intent.client_order_id
            for workflow in self.execution.workflows
            if workflow.status.value == "quarantined"
        )

    def _active_workflows(self) -> tuple[Any, ...]:
        if self.execution is None:
            return ()
        terminal = {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.BLOCKED,
        }
        return tuple(workflow for workflow in self.execution.workflows if workflow.status not in terminal)

    def _advance_workflows(self, now_ms: int) -> tuple[str, ...]:
        """Make one bounded observation attempt for each existing live order."""
        if self.execution is None:
            return ()
        reasons: list[str] = []
        for workflow in self._active_workflows():
            try:
                result = self.execution.advance(workflow.intent.client_order_id, now_ms=now_ms)
            except Exception as exc:
                self.execution.stop_increase()
                reasons.append(f"order_advance_failed:{type(exc).__name__}")
                continue
            if result.dispatch is not None and result.dispatch.status not in {"submitted", "cancel_requested"}:
                self.execution.stop_increase()
                reasons.append(result.dispatch.reason or f"order_dispatch_{result.dispatch.status}")
        if self._quarantined():
            self.execution.stop_increase()
            reasons.append("quarantined_order_status")
        if self._active_workflows():
            reasons.append("open_order_workflows")
        return tuple(dict.fromkeys(reasons))

    def _check_execution_recovery(self, checks: RiskInputs) -> tuple[str, ...]:
        """Require durable local recovery and a fresh venue/account reconciliation.

        The booleans in ``RiskInputs`` are an independent risk input.  They do
        not prove that the execution adapter actually queried the venue after a
        restart, so a recovered execution service must expose the explicit
        read-only ``reconcile_execution`` hook as well.  An adapter that cannot
        provide that hook remains fail closed and cannot resume opening orders.
        """
        if not self._execution_recovery_required:
            return ()
        known = {
            workflow.intent.client_order_id: workflow
            for workflow in (self.execution.workflows if self.execution is not None else ())
        }
        if not self._execution_recovery_ids or any(order_id not in known for order_id in self._execution_recovery_ids):
            return ("execution_state_recovery_required",)
        if any(known[order_id].status not in {
            OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.BLOCKED
        } for order_id in self._execution_recovery_ids):
            return ("execution_state_recovery_required",)
        if checks.orders_reconciled is not True or checks.positions_reconciled is not True:
            return ("execution_state_reconciliation_required",)

        if self.execution is None:
            return ("execution_reconciliation_not_configured",)
        reconciler = getattr(self.execution, "reconcile_execution", None)
        if not callable(reconciler):
            return ("execution_reconciliation_not_configured",)
        try:
            evidence = reconciler(
                client_order_ids=self._execution_recovery_ids,
                workflows=tuple(
                    next(
                        workflow
                        for workflow in self.execution.workflows
                        if workflow.intent.client_order_id == order_id
                    )
                    for order_id in self._execution_recovery_ids
                ),
            )
        except Exception as exc:
            return (f"execution_reconciliation_failed:{type(exc).__name__}",)
        if inspect.isawaitable(evidence):
            return ("execution_reconciliation_async_unsupported",)
        if not isinstance(evidence, Mapping):
            return ("execution_reconciliation_evidence_invalid",)
        if evidence.get("orders_reconciled") is not True or evidence.get("positions_reconciled") is not True:
            return ("execution_state_reconciliation_required",)
        self._execution_recovery_required = False
        self._execution_recovery_ids = ()
        return ()

    @staticmethod
    def _signed_positions(positions: tuple[Position, ...]) -> dict[str, Decimal]:
        by_symbol: dict[str, Decimal] = {}
        for position in positions:
            if position.symbol in by_symbol:
                raise ValueError(f"duplicate_position_symbol:{position.symbol}")
            by_symbol[position.symbol] = position.quantity if position.side == "long" else -position.quantity
        return by_symbol

    def _order_deltas(
        self,
        *,
        portfolio: Portfolio,
        positions: tuple[Position, ...],
        market: MarketCycle,
        created_at_ms: int,
    ) -> tuple[OrderIntent, ...]:
        """Build account-position deltas and never flip through zero in one cycle."""
        current = self._signed_positions(positions)
        targets = {target.symbol: target for target in portfolio.targets}
        observations = {item.symbol: item for item in market.observations}
        steps = {item.symbol: item.quantity_step for item in market.observations}
        intents: list[OrderIntent] = []
        for symbol in sorted(set(current) | set(targets)):
            observation = observations.get(symbol)
            if observation is None:
                if current.get(symbol, Decimal(0)) != 0:
                    raise ValueError(f"position_market_price_unknown:{symbol}")
                continue
            current_signed = current.get(symbol, Decimal(0))
            target = targets.get(symbol)
            target_signed = Decimal(0)
            if target is not None:
                target_signed = target.quantity if target.side == "long" else -target.quantity

            # Reversals take two reconciled cycles. The first cycle only closes
            # the old side, avoiding a transient gross exposure above policy.
            if current_signed and target_signed and (current_signed > 0) != (target_signed > 0):
                delta = -current_signed
                reduce_only = True
            else:
                delta = target_signed - current_signed
                reduce_only = bool(current_signed and delta and (current_signed > 0) != (delta > 0))
                if current_signed and target_signed == 0:
                    reduce_only = True
            if delta == 0:
                continue
            quantity = abs(delta)
            step = steps[symbol]
            if quantity % step != 0:
                raise ValueError(f"position_delta_not_step_aligned:{symbol}")
            side = "BUY" if delta > 0 else "SELL"
            limit_price = _limit_price(observation, side)
            if not reduce_only and (
                quantity < observation.min_quantity
                or quantity * limit_price < observation.min_notional
            ):
                raise ValueError(f"order_below_exchange_minimum:{symbol}")
            intents.append(OrderIntent(
                client_order_id=_venue_client_order_id(
                    f"{self.mode.value}:{market.as_of_ms}", symbol, side
                ),
                symbol=symbol,
                side=side,
                quantity=quantity,
                quantity_step=step,
                limit_price=limit_price,
                created_at_ms=created_at_ms,
                timeout_at_ms=created_at_ms + self.order_timeout_seconds * 1000,
                reduce_only=reduce_only,
                strategy_id="cross_sectional_momentum_v1",
            ))
        return tuple(intents)

    async def run_once(self) -> CycleResult:
        async with self._lock:
            workflow_reasons = self._advance_workflows(self.clock_ms())
            market = await self.market_source.collect()
            cycle_id, version = self._next_cycle_id(market.as_of_ms)
            previous = self.checkpoint.load() or {}
            if (
                self.mode is not OrchestratorMode.DRY_RUN
                and previous.get("as_of_ms") == market.as_of_ms
                and (previous.get("status") == "dispatching" or previous.get("order_ids"))
            ):
                # Reusing a candle must never create a second set of orders.
                # Do not rewrite the checkpoint, which is the recovery evidence.
                return CycleResult(
                    cycle_id=cycle_id,
                    mode=self.mode,
                    status="blocked",
                    as_of_ms=market.as_of_ms,
                    reasons=("duplicate_market_cycle",),
                    quarantined_order_ids=self._quarantined(),
                    checkpoint_version=version,
                )
            reasons: list[str] = []
            reasons.extend(workflow_reasons)
            if not market.connected:
                reasons.append("market_disconnected")
            if not market.fresh:
                reasons.append(market.reason or "market_data_stale")
            if not market.complete:
                reasons.append("market_data_incomplete")
            if not market.observations:
                reasons.append("market_observations_empty")
            observation_times = {item.as_of_ms for item in market.observations}
            if (
                len(observation_times) != 1
                or next(iter(observation_times), -1) != market.as_of_ms
                or market.as_of_ms % (15 * 60 * 1000) != 0
            ):
                reasons.append("market_observation_timestamps_mismatch")
            if reasons:
                result = CycleResult(cycle_id, self.mode, "blocked", market.as_of_ms, tuple(dict.fromkeys(reasons)), checkpoint_version=version)
                self._append_event(result)
                self._save_checkpoint(cycle_id=cycle_id, version=version, result=result)
                return result

            account = await _resolve(self.account_source()) if self.account_source else None
            if not isinstance(account, Account) or account.equity is None:
                result = CycleResult(cycle_id, self.mode, "blocked", market.as_of_ms, ("account_equity_unknown",), checkpoint_version=version)
                self._append_event(result)
                self._save_checkpoint(cycle_id=cycle_id, version=version, result=result)
                return result
            if account.positions is None:
                result = CycleResult(cycle_id, self.mode, "blocked", market.as_of_ms, ("account_positions_unknown",), checkpoint_version=version)
                self._append_event(result)
                self._save_checkpoint(cycle_id=cycle_id, version=version, result=result)
                return result
            if account.day_start_equity is None or account.peak_equity is None:
                result = CycleResult(cycle_id, self.mode, "blocked", market.as_of_ms, ("account_reference_equity_unknown",), checkpoint_version=version)
                self._append_event(result)
                self._save_checkpoint(cycle_id=cycle_id, version=version, result=result)
                return result

            signals = calculate_cross_sectional_momentum(
                market.observations, market.as_of_ms, equity=account.equity,
            )
            # 以标记价与开仓限价中的较高者计算手数，避免向上取整导致空头超预算。
            shorts = {signal.symbol for signal in signals if signal.side == "short"}
            prices = {
                item.symbol: _limit_price(item, "SELL") if item.symbol in shorts else item.price
                for item in market.observations
            }
            steps = {item.symbol: item.quantity_step for item in market.observations}
            minimums = {item.symbol: item.min_quantity for item in market.observations}
            notionals = {item.symbol: item.min_notional for item in market.observations}
            volatilities = {
                item.symbol: max(item.vol_by_timeframe.values(), default=Decimal(1))
                for item in market.observations
            }
            portfolio = allocate_targets(
                signals,
                prices,
                account.equity,
                quantity_steps=steps,
                min_quantities=minimums,
                min_notionals=notionals,
                volatilities=volatilities,
                as_of_ms=market.as_of_ms,
            )
            checks = await _resolve(self.checks_source()) if self.checks_source else RiskInputs()
            if not isinstance(checks, RiskInputs):
                checks = RiskInputs()
            checks = checks.model_copy(update={
                "data_fresh": checks.data_fresh and market.fresh,
                "data_complete": checks.data_complete and market.complete,
                "market_connected": checks.market_connected and market.connected,
            })
            risk = evaluate_risk(account, checks, portfolio)
            recovery_reasons = self._check_execution_recovery(checks)
            quarantined = self._quarantined()
            reasons.extend(risk.reasons)
            reasons.extend(recovery_reasons)
            if quarantined:
                reasons.append("quarantined_order_status")
            order_ids: list[str] = []
            can_submit_any = (
                self.mode is not OrchestratorMode.DRY_RUN
                and self.execution is not None
                and not quarantined
                and not recovery_reasons
                and not self._active_workflows()
                and not workflow_reasons
            )
            if self.mode is not OrchestratorMode.DRY_RUN and self.execution is None:
                reasons.append("execution_not_configured")
            if can_submit_any:
                try:
                    deltas = self._order_deltas(
                        portfolio=portfolio,
                        positions=account.positions,
                        market=market,
                        created_at_ms=self.clock_ms(),
                    )
                except ValueError as exc:
                    reasons.append(str(exc))
                    deltas = ()

                safety_checks_passed = all(
                    getattr(checks, name) is True
                    for name in (
                        "data_fresh", "data_complete", "ledger_reconciled", "orders_reconciled",
                        "balances_reconciled", "positions_reconciled", "protection_known",
                        "market_connected", "exchange_connected",
                    )
                )
                intents = tuple(
                    intent for intent in deltas
                    if risk.allow_increase or intent.reduce_only
                ) if safety_checks_passed else ()

                if intents:
                    planned_ids = tuple(intent.client_order_id for intent in intents)
                    self._reserve_dispatch(
                        cycle_id=cycle_id,
                        version=version,
                        as_of_ms=market.as_of_ms,
                        order_ids=planned_ids,
                    )
                    for intent in intents:
                        try:
                            service_result = self.execution.start(intent)
                        except Exception as exc:
                            self.execution.stop_increase()
                            order_ids.append(intent.client_order_id)
                            reasons.append(f"execution_dispatch_failed:{type(exc).__name__}")
                            break
                        order_ids.append(intent.client_order_id)
                        dispatch = service_result.dispatch
                        if dispatch is None or dispatch.status != "submitted":
                            self.execution.stop_increase()
                            dispatch_status = "unconfirmed" if dispatch is None else dispatch.status
                            dispatch_reason = "missing_dispatch_result" if dispatch is None else dispatch.reason
                            reasons.append(f"execution_dispatch_{dispatch_status}:{dispatch_reason}")
                            break
                    # Persist the exact set that may have reached the venue.
                    self._execution_recovery_ids = tuple(order_ids)
            status = "completed" if not reasons else "blocked"
            if order_ids or quarantined or self._active_workflows() or recovery_reasons:
                cycle_risk_mode = "reduce_only"
            else:
                cycle_risk_mode = risk.mode
            quarantined = self._quarantined()
            result = CycleResult(
                cycle_id=cycle_id,
                mode=self.mode,
                status=status,
                as_of_ms=market.as_of_ms,
                reasons=tuple(dict.fromkeys(reasons)),
                signals=signals,
                portfolio=portfolio,
                risk_mode=cycle_risk_mode,
                order_ids=tuple(order_ids),
                quarantined_order_ids=quarantined,
                checkpoint_version=version,
            )
            self._append_event(result)
            self._save_checkpoint(cycle_id=cycle_id, version=version, result=result)
            return result

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run cycles until cancelled or a supplied stop event is set."""
        stop_event = stop_event or asyncio.Event()
        while not stop_event.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue


__all__ = [
    "CollectorMarketSource",
    "CycleResult",
    "MarketCycle",
    "MemoryCheckpointStore",
    "OrchestratorMode",
    "StrategyOrchestrator",
]
