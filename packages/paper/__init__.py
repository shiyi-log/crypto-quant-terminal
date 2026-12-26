"""Durable paper execution and paper/Demo comparison contracts.

The paper engine consumes an observed market quote.  It never creates a quote
when the market source is unavailable, and it refuses values explicitly marked
as synthetic.  The SQLite ledger is intentionally small and append oriented so
that a process restart can rebuild positions and the observation window.
"""

from __future__ import annotations

import json
import hashlib
from contextlib import contextmanager
import sqlite3
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

DAY_MS = 24 * 60 * 60 * 1000
OBSERVATION_DAYS = 30
ZERO = Decimal("0")


class PaperValidationError(ValueError):
    """An order or market observation cannot be used by the paper engine."""


def _decimal(value: object, name: str, *, positive: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PaperValidationError(f"{name} must be a finite Decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PaperValidationError(f"{name} must be a finite Decimal") from exc
    if not result.is_finite() or (positive and result <= ZERO):
        raise PaperValidationError(f"{name} must be {'positive and ' if positive else ''}finite")
    return result


def _timestamp(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PaperValidationError(f"{name} must be a non-negative integer")
    return value


@dataclass(frozen=True, slots=True)
class MarketQuote:
    """A real, observed quote used for a deterministic paper fill."""

    symbol: str
    bid: Decimal
    ask: Decimal
    mark_price: Decimal
    as_of_ms: int
    source: str
    funding_rate: Decimal = ZERO
    funding_time_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol or self.symbol != self.symbol.upper():
            raise PaperValidationError("symbol must be a non-empty uppercase string")
        object.__setattr__(self, "bid", _decimal(self.bid, "bid", positive=True))
        object.__setattr__(self, "ask", _decimal(self.ask, "ask", positive=True))
        object.__setattr__(self, "mark_price", _decimal(self.mark_price, "mark_price", positive=True))
        object.__setattr__(self, "funding_rate", _decimal(self.funding_rate, "funding_rate"))
        _timestamp(self.as_of_ms, "as_of_ms")
        if self.funding_time_ms is not None:
            _timestamp(self.funding_time_ms, "funding_time_ms")
            if self.funding_time_ms > self.as_of_ms:
                raise PaperValidationError("funding_time_ms must identify a settlement at or before the quote")
        if self.ask < self.bid:
            raise PaperValidationError("ask must be greater than or equal to bid")
        if not isinstance(self.source, str) or not self.source.strip():
            raise PaperValidationError("source is required")
        if self.source.lower().startswith("synthetic") or self.source.lower() in {"demo_synthetic", "fake"}:
            raise PaperValidationError("synthetic market observations are not accepted")

    @property
    def mid_price(self) -> Decimal:
        return (self.bid + self.ask) / Decimal("2")


@dataclass(frozen=True, slots=True)
class PaperOrder:
    order_id: str
    symbol: str
    side: str
    quantity: Decimal
    order_type: str = "LIMIT"
    limit_price: Decimal | None = None
    reduce_only: bool = False
    created_at_ms: int = 0
    strategy_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id.strip():
            raise PaperValidationError("order_id is required")
        if not isinstance(self.symbol, str) or not self.symbol or self.symbol != self.symbol.upper():
            raise PaperValidationError("symbol must be a non-empty uppercase string")
        if self.side not in {"BUY", "SELL"}:
            raise PaperValidationError("side must be BUY or SELL")
        if self.order_type not in {"LIMIT", "MARKET"}:
            raise PaperValidationError("order_type must be LIMIT or MARKET")
        object.__setattr__(self, "quantity", _decimal(self.quantity, "quantity", positive=True))
        if self.limit_price is not None:
            object.__setattr__(self, "limit_price", _decimal(self.limit_price, "limit_price", positive=True))
        if self.order_type == "LIMIT" and self.limit_price is None:
            raise PaperValidationError("limit orders require limit_price")
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise PaperValidationError("market orders cannot include limit_price")
        if type(self.reduce_only) is not bool:
            raise PaperValidationError("reduce_only must be a bool")
        _timestamp(self.created_at_ms, "created_at_ms")


@dataclass(frozen=True, slots=True)
class PaperFill:
    fill_id: str
    order_id: str
    symbol: str
    side: str
    quantity: Decimal
    expected_price: Decimal
    actual_price: Decimal
    fee: Decimal
    funding_fee: Decimal
    occurred_at_ms: int
    source: str

    def __post_init__(self) -> None:
        if not isinstance(self.fill_id, str) or not self.fill_id.strip() or not isinstance(self.order_id, str) or not self.order_id.strip():
            raise PaperValidationError("fill_id and order_id are required")
        if not isinstance(self.symbol, str) or not self.symbol or self.symbol != self.symbol.upper():
            raise PaperValidationError("symbol must be a non-empty uppercase string")
        if self.side not in {"BUY", "SELL"}:
            raise PaperValidationError("side must be BUY or SELL")
        if not isinstance(self.source, str) or not self.source.strip():
            raise PaperValidationError("source is required")
        if self.source.lower().startswith("synthetic") or self.source.lower() in {"demo_synthetic", "fake"}:
            raise PaperValidationError("synthetic fills are not accepted")
        object.__setattr__(self, "quantity", _decimal(self.quantity, "quantity", positive=True))
        object.__setattr__(self, "expected_price", _decimal(self.expected_price, "expected_price", positive=True))
        object.__setattr__(self, "actual_price", _decimal(self.actual_price, "actual_price", positive=True))
        object.__setattr__(self, "fee", _decimal(self.fee, "fee"))
        if self.fee < ZERO:
            raise PaperValidationError("fee cannot be negative")
        object.__setattr__(self, "funding_fee", _decimal(self.funding_fee, "funding_fee"))
        _timestamp(self.occurred_at_ms, "occurred_at_ms")


@dataclass(frozen=True, slots=True)
class PositionState:
    symbol: str
    quantity: Decimal
    average_price: Decimal


@dataclass(frozen=True, slots=True)
class PaperSnapshot:
    run_id: str
    as_of_ms: int
    cash: Decimal
    equity: Decimal
    unrealized_pnl: Decimal
    realized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    positions: tuple[PositionState, ...]
    mark_prices: tuple[tuple[str, Decimal, int], ...] = ()


@dataclass(frozen=True, slots=True)
class ObservationStatus:
    run_id: str
    started_at_ms: int
    as_of_ms: int
    elapsed_days: Decimal
    required_days: int
    ready: bool
    reason: str


class PaperLedger(Protocol):
    def ensure_run(self, run_id: str, mode: str, started_at_ms: int, initial_equity: Decimal) -> None: ...

    def save_order(self, run_id: str, order: PaperOrder, status: str) -> None: ...

    def append_fill(self, run_id: str, fill: PaperFill) -> None: ...

    def append_funding(self, run_id: str, symbol: str, amount: Decimal, mark_price: Decimal, rate: Decimal, as_of_ms: int) -> None: ...

    def append_snapshot(self, snapshot: PaperSnapshot) -> None: ...

    def record_observation(self, run_id: str, as_of_ms: int) -> None: ...


class SQLitePaperLedger:
    """SQLite persistence with idempotent order, fill and snapshot writes."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def transaction(self):
        """Keep nested writes in the same SQLite transaction for a whole paper decision."""
        with self._lock:
            if self._connection.in_transaction:
                yield
                return
            with self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                yield

    def _fingerprint(self, run_id: str) -> str:
        digest = hashlib.sha256()
        for table in ("paper_runs", "paper_orders", "paper_fills", "paper_funding", "paper_observations"):
            digest.update(table.encode())
            rows = self._connection.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY 2", (run_id,))
            for row in rows:
                digest.update(self._json(tuple(row)).encode())
        latest = self._connection.execute(
            "SELECT * FROM paper_snapshot_series WHERE run_id=? ORDER BY as_of_ms DESC, revision DESC LIMIT 1",
            (run_id,)).fetchone()
        if latest:
            digest.update(self._json(tuple(latest)).encode())
        return digest.hexdigest()

    def checkpoint(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT payload, digest FROM paper_cycles WHERE run_id=? ORDER BY decision_ms DESC LIMIT 1",
                (run_id,)).fetchone()
            if row is None:
                if self.run(run_id) is not None:
                    raise PaperValidationError("paper ledger checkpoint missing")
                return None
            if hashlib.sha256((self._fingerprint(run_id)+row[0]).encode()).hexdigest() != row[1]:
                raise PaperValidationError("paper ledger checkpoint mismatch")
            return json.loads(row[0])

    def save_cycle(self, run_id: str, payload: dict) -> None:
        with self.transaction():
            encoded = self._json(payload)
            digest = hashlib.sha256((self._fingerprint(run_id)+encoded).encode()).hexdigest()
            self._connection.execute(
                "INSERT INTO paper_cycles(run_id,decision_ms,payload,digest) VALUES(?,?,?,?)",
                (run_id, payload["decision_ms"], encoded, digest))

    def _create_schema(self) -> None:
        with self.transaction():
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS paper_runs (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL CHECK(mode IN ('paper','demo')),
                    started_at_ms INTEGER NOT NULL,
                    initial_equity TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS paper_cycles (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    decision_ms INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    PRIMARY KEY(run_id,decision_ms)
                );
                CREATE TABLE IF NOT EXISTS paper_orders (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    order_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    PRIMARY KEY(run_id, order_id)
                );
                CREATE TABLE IF NOT EXISTS paper_fills (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    fill_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    occurred_at_ms INTEGER NOT NULL,
                    PRIMARY KEY(run_id, fill_id)
                );
                CREATE TABLE IF NOT EXISTS paper_funding (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    funding_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    mark_price TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    as_of_ms INTEGER NOT NULL,
                    PRIMARY KEY(run_id, funding_id)
                );
                CREATE TABLE IF NOT EXISTS paper_snapshots (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    as_of_ms INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY(run_id, as_of_ms)
                );
                CREATE TABLE IF NOT EXISTS paper_snapshot_revisions (
                    run_id TEXT NOT NULL,
                    as_of_ms INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY(run_id, as_of_ms, revision),
                    FOREIGN KEY(run_id, as_of_ms) REFERENCES paper_snapshots(run_id, as_of_ms)
                );
                CREATE VIEW IF NOT EXISTS paper_snapshot_series AS
                    SELECT run_id, as_of_ms, 0 AS revision, payload FROM paper_snapshots
                    UNION ALL
                    SELECT run_id, as_of_ms, revision, payload FROM paper_snapshot_revisions;
                CREATE TABLE IF NOT EXISTS paper_observations (
                    run_id TEXT NOT NULL REFERENCES paper_runs(run_id),
                    as_of_ms INTEGER NOT NULL,
                    PRIMARY KEY(run_id, as_of_ms)
                );
                """
            )

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def ensure_run(self, run_id: str, mode: str, started_at_ms: int, initial_equity: Decimal) -> None:
        if mode not in {"paper", "demo"}:
            raise PaperValidationError("mode must be paper or demo")
        _timestamp(started_at_ms, "started_at_ms")
        initial = _decimal(initial_equity, "initial_equity", positive=True)
        with self.transaction():
            self._connection.execute(
                "INSERT OR IGNORE INTO paper_runs(run_id,mode,started_at_ms,initial_equity,created_at_ms) VALUES(?,?,?,?,?)",
                (run_id, mode, started_at_ms, str(initial), started_at_ms),
            )
            row = self._connection.execute("SELECT mode, started_at_ms, initial_equity FROM paper_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row[0] != mode or int(row[1]) != started_at_ms or Decimal(row[2]) != initial:
                raise PaperValidationError("run_id already exists with different immutable metadata")

    def save_order(self, run_id: str, order: PaperOrder, status: str) -> None:
        payload = {
            "order_id": order.order_id,
            "symbol": order.symbol,
            "side": order.side,
            "quantity": str(order.quantity),
            "order_type": order.order_type,
            "limit_price": str(order.limit_price) if order.limit_price is not None else None,
            "reduce_only": order.reduce_only,
            "created_at_ms": order.created_at_ms,
            "strategy_id": order.strategy_id,
        }
        with self.transaction():
            existing = self._connection.execute("SELECT payload FROM paper_orders WHERE run_id=? AND order_id=?", (run_id, order.order_id)).fetchone()
            encoded = self._json(payload)
            if existing is not None and existing[0] != encoded:
                raise PaperValidationError("order_id already exists with different content")
            self._connection.execute(
                "INSERT OR IGNORE INTO paper_orders(run_id,order_id,payload,status,created_at_ms) VALUES(?,?,?,?,?)",
                (run_id, order.order_id, encoded, status, order.created_at_ms),
            )
            self._connection.execute("UPDATE paper_orders SET status=? WHERE run_id=? AND order_id=?", (status, run_id, order.order_id))

    def append_fill(self, run_id: str, fill: PaperFill) -> None:
        payload = {key: str(value) if isinstance(value, Decimal) else value for key, value in {
            "fill_id": fill.fill_id,
            "order_id": fill.order_id,
            "symbol": fill.symbol,
            "side": fill.side,
            "quantity": fill.quantity,
            "expected_price": fill.expected_price,
            "actual_price": fill.actual_price,
            "fee": fill.fee,
            "funding_fee": fill.funding_fee,
            "occurred_at_ms": fill.occurred_at_ms,
            "source": fill.source,
        }.items()}
        encoded = self._json(payload)
        with self.transaction():
            existing = self._connection.execute("SELECT payload FROM paper_fills WHERE run_id=? AND fill_id=?", (run_id, fill.fill_id)).fetchone()
            if existing is not None and existing[0] != encoded:
                raise PaperValidationError("fill_id already exists with different content")
            self._connection.execute(
                "INSERT OR IGNORE INTO paper_fills(run_id,fill_id,order_id,payload,occurred_at_ms) VALUES(?,?,?,?,?)",
                (run_id, fill.fill_id, fill.order_id, encoded, fill.occurred_at_ms),
            )

    def append_funding(self, run_id: str, symbol: str, amount: Decimal, mark_price: Decimal, rate: Decimal, as_of_ms: int) -> None:
        if not isinstance(symbol, str) or not symbol or symbol != symbol.upper():
            raise PaperValidationError("symbol must be a non-empty uppercase string")
        amount = _decimal(amount, "funding amount")
        mark_price = _decimal(mark_price, "funding mark_price", positive=True)
        rate = _decimal(rate, "funding rate")
        as_of_ms = _timestamp(as_of_ms, "funding as_of_ms")
        funding_id = f"{symbol}:{as_of_ms}"
        with self.transaction():
            existing = self._connection.execute(
                "SELECT symbol,amount,mark_price,rate,as_of_ms FROM paper_funding WHERE run_id=? AND funding_id=?",
                (run_id, funding_id),
            ).fetchone()
            if existing is not None:
                same = (
                    existing[0] == symbol
                    and Decimal(existing[1]) == amount
                    and Decimal(existing[2]) == mark_price
                    and Decimal(existing[3]) == rate
                    and int(existing[4]) == as_of_ms
                )
                if not same:
                    raise PaperValidationError("funding_id already exists with different content")
                return
            self._connection.execute(
                "INSERT INTO paper_funding(run_id,funding_id,symbol,amount,mark_price,rate,as_of_ms) VALUES(?,?,?,?,?,?,?)",
                (run_id, funding_id, symbol, str(amount), str(mark_price), str(rate), as_of_ms),
            )

    def append_snapshot(self, snapshot: PaperSnapshot, *, _event_revision: int | None = None) -> None:
        payload = {
            "cash": str(snapshot.cash),
            "equity": str(snapshot.equity),
            "unrealized_pnl": str(snapshot.unrealized_pnl),
            "realized_pnl": str(snapshot.realized_pnl),
            "fees": str(snapshot.fees),
            "funding": str(snapshot.funding),
            "positions": [{"symbol": p.symbol, "quantity": str(p.quantity), "average_price": str(p.average_price)} for p in snapshot.positions],
            "mark_prices": {
                symbol: {"price": str(price), "as_of_ms": as_of_ms}
                for symbol, price, as_of_ms in snapshot.mark_prices
            },
        }
        encoded = self._json(payload)
        with self.transaction():
            existing = self._connection.execute(
                "SELECT payload, revision FROM paper_snapshot_series WHERE run_id=? AND as_of_ms=? "
                "ORDER BY revision DESC LIMIT 1",
                (snapshot.run_id, snapshot.as_of_ms),
            ).fetchone()
            if existing is not None:
                if existing[0] == encoded:
                    return
                # 同一时刻只有新增成交或资金费能推进账本版本，保留原始快照。
                if _event_revision is None or _event_revision <= existing[1]:
                    raise PaperValidationError("snapshot key already exists with different content")
                self._connection.execute(
                    "INSERT INTO paper_snapshot_revisions(run_id,as_of_ms,revision,payload) VALUES(?,?,?,?)",
                    (snapshot.run_id, snapshot.as_of_ms, _event_revision, encoded),
                )
                return
            self._connection.execute(
                "INSERT INTO paper_snapshots(run_id,as_of_ms,payload) VALUES(?,?,?)",
                (snapshot.run_id, snapshot.as_of_ms, encoded),
            )

    def latest_marks(self, run_id: str) -> dict[str, tuple[Decimal, int]]:
        """Return the last persisted real mark for each symbol, if available."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload FROM paper_snapshot_series WHERE run_id=? "
                "ORDER BY as_of_ms DESC, revision DESC",
                (run_id,),
            )
            for row in rows:
                raw_marks = json.loads(row[0]).get("mark_prices")
                if isinstance(raw_marks, dict):
                    break
            else:
                return {}
        marks: dict[str, tuple[Decimal, int]] = {}
        for symbol, raw in raw_marks.items():
            if not isinstance(raw, dict):
                raise PaperValidationError("persisted mark price is malformed")
            price = _decimal(raw.get("price"), "persisted_mark_price", positive=True)
            as_of_ms = _timestamp(raw.get("as_of_ms"), "persisted_mark_as_of_ms")
            marks[str(symbol)] = (price, as_of_ms)
        return marks

    def record_observation(self, run_id: str, as_of_ms: int) -> None:
        _timestamp(as_of_ms, "as_of_ms")
        with self.transaction():
            self._connection.execute("INSERT OR IGNORE INTO paper_observations(run_id,as_of_ms) VALUES(?,?)", (run_id, as_of_ms))

    def run(self, run_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute("SELECT * FROM paper_runs WHERE run_id=?", (run_id,)).fetchone()

    def fills(self, run_id: str) -> tuple[PaperFill, ...]:
        with self._lock:
            rows = self._connection.execute("SELECT payload FROM paper_fills WHERE run_id=? ORDER BY occurred_at_ms, rowid", (run_id,)).fetchall()
        result: list[PaperFill] = []
        for row in rows:
            item = json.loads(row[0])
            result.append(PaperFill(**{key: (Decimal(value) if key in {"quantity", "expected_price", "actual_price", "fee", "funding_fee"} else value) for key, value in item.items()}))
        return tuple(result)

    def funding(self, run_id: str) -> tuple[tuple[str, Decimal, Decimal, Decimal, int], ...]:
        with self._lock:
            rows = self._connection.execute("SELECT symbol,amount,mark_price,rate,as_of_ms FROM paper_funding WHERE run_id=? ORDER BY as_of_ms", (run_id,)).fetchall()
        return tuple((row[0], Decimal(row[1]), Decimal(row[2]), Decimal(row[3]), int(row[4])) for row in rows)

    def observation_times(self, run_id: str) -> tuple[int, ...]:
        with self._lock:
            rows = self._connection.execute("SELECT as_of_ms FROM paper_observations WHERE run_id=? ORDER BY as_of_ms", (run_id,)).fetchall()
        return tuple(int(row[0]) for row in rows)


class PaperEngine:
    """A restartable paper account driven by observed quotes."""

    def __init__(
        self,
        ledger: SQLitePaperLedger,
        *,
        run_id: str,
        started_at_ms: int,
        initial_equity: Decimal = Decimal("1000"),
        fee_rate: Decimal = Decimal("0.0004"),
        slippage_bps: Decimal = Decimal("1"),
        mode: str = "paper",
    ):
        self.ledger = ledger
        self.run_id = run_id
        self.started_at_ms = _timestamp(started_at_ms, "started_at_ms")
        self.initial_equity = _decimal(initial_equity, "initial_equity", positive=True)
        self.fee_rate = _decimal(fee_rate, "fee_rate")
        self.slippage_bps = _decimal(slippage_bps, "slippage_bps")
        if self.fee_rate < ZERO or self.slippage_bps < ZERO:
            raise PaperValidationError("cost rates cannot be negative")
        self.mode = mode
        self.ledger.ensure_run(run_id, mode, self.started_at_ms, self.initial_equity)
        self._positions: dict[str, PositionState] = {}
        self._cash = self.initial_equity
        self._realized_pnl = ZERO
        self._fees = ZERO
        self._funding = ZERO
        self._applied_fill_ids: set[str] = set()
        self._applied_funding_ids: set[str] = set()
        self._last_fill_ms: dict[str, int] = {}
        self._latest_mark_prices: dict[str, tuple[Decimal, int]] = {}
        # Observations are an append-only time series.  Keep the latest
        # accepted timestamp in memory so a restarted engine also rejects a
        # quote that would move the account clock backwards.
        observation_times = self.ledger.observation_times(self.run_id)
        self._last_observation_ms = max(observation_times, default=self.started_at_ms)
        self._rebuild()

    def _rebuild(self) -> None:
        for fill in self.ledger.fills(self.run_id):
            self._apply_fill(fill, persist=False)
        for symbol, amount, _, _, as_of_ms in self.ledger.funding(self.run_id):
            self._applied_funding_ids.add(f"{symbol}:{as_of_ms}")
            self._cash += amount
            self._funding += amount
        self._latest_mark_prices = self.ledger.latest_marks(self.run_id)

    @property
    def positions(self) -> tuple[PositionState, ...]:
        return tuple(sorted(self._positions.values(), key=lambda item: item.symbol))

    def _apply_fill(self, fill: PaperFill, *, persist: bool) -> None:
        if fill.fill_id in self._applied_fill_ids:
            return
        signed = fill.quantity if fill.side == "BUY" else -fill.quantity
        old = self._positions.get(fill.symbol, PositionState(fill.symbol, ZERO, ZERO))
        old_quantity = old.quantity
        new_quantity = old_quantity + signed
        realized = ZERO
        if old_quantity != ZERO and old_quantity * signed < ZERO:
            closed = min(abs(old_quantity), abs(signed))
            realized = closed * (fill.actual_price - old.average_price) * (1 if old_quantity > ZERO else -1)
        if new_quantity == ZERO:
            self._positions.pop(fill.symbol, None)
        elif old_quantity == ZERO or old_quantity * signed > ZERO:
            total = abs(old_quantity) + abs(signed)
            average = ((abs(old_quantity) * old.average_price) + (abs(signed) * fill.actual_price)) / total
            self._positions[fill.symbol] = PositionState(fill.symbol, new_quantity, average)
        elif old_quantity * new_quantity > ZERO:
            self._positions[fill.symbol] = PositionState(fill.symbol, new_quantity, old.average_price)
        else:
            self._positions[fill.symbol] = PositionState(fill.symbol, new_quantity, fill.actual_price)
        self._cash += realized - fill.fee + fill.funding_fee
        self._realized_pnl += realized
        self._fees += fill.fee
        self._funding += fill.funding_fee
        self._applied_fill_ids.add(fill.fill_id)
        self._last_fill_ms[fill.symbol] = max(self._last_fill_ms.get(fill.symbol, 0), fill.occurred_at_ms)
        if persist:
            self.ledger.append_fill(self.run_id, fill)

    def _execution_price(self, order: PaperOrder, quote: MarketQuote) -> Decimal | None:
        if order.symbol != quote.symbol:
            raise PaperValidationError("order and quote symbols must match")
        if order.order_type == "LIMIT":
            assert order.limit_price is not None
            if order.side == "BUY" and order.limit_price >= quote.ask:
                return order.limit_price
            if order.side == "SELL" and order.limit_price <= quote.bid:
                return order.limit_price
            return None
        impact = self.slippage_bps / Decimal("10000")
        return (quote.ask * (Decimal("1") + impact)) if order.side == "BUY" else (quote.bid * (Decimal("1") - impact))

    def _validate_quote_order(self, quote: MarketQuote) -> None:
        """Reject observations that would move a symbol or account clock backwards."""
        previous = self._latest_mark_prices.get(quote.symbol)
        if previous is not None and quote.as_of_ms < previous[1]:
            raise PaperValidationError(
                f"quote for {quote.symbol} is older than the latest mark price"
            )
        if quote.as_of_ms < self._last_observation_ms:
            raise PaperValidationError("quote as_of_ms cannot move backwards")

    def _record_observation(self, as_of_ms: int) -> None:
        self._last_observation_ms = max(self._last_observation_ms, as_of_ms)
        self.ledger.record_observation(self.run_id, as_of_ms)

    def submit(self, order: PaperOrder, quote: MarketQuote) -> PaperFill | None:
        self._validate_quote_order(quote)
        if quote.as_of_ms < order.created_at_ms:
            raise PaperValidationError("quote as_of_ms cannot precede order creation")
        fill_quantity = order.quantity
        if order.reduce_only:
            position = self._positions.get(order.symbol)
            can_reduce = position is not None and (
                (order.side == "BUY" and position.quantity < ZERO)
                or (order.side == "SELL" and position.quantity > ZERO)
            )
            if not can_reduce:
                self.ledger.save_order(self.run_id, order, "rejected")
                self._record_observation(quote.as_of_ms)
                return None
            assert position is not None
            fill_quantity = min(order.quantity, abs(position.quantity))
        execution_price = self._execution_price(order, quote)
        self.ledger.save_order(self.run_id, order, "open")
        if execution_price is None:
            self.ledger.save_order(self.run_id, order, "unfilled")
            self._record_observation(quote.as_of_ms)
            return None
        expected = order.limit_price or quote.mid_price
        fee = fill_quantity * execution_price * self.fee_rate
        fill = PaperFill(
            fill_id=f"{self.run_id}:{order.order_id}",
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=fill_quantity,
            expected_price=expected,
            actual_price=execution_price,
            fee=fee,
            funding_fee=ZERO,
            occurred_at_ms=quote.as_of_ms,
            source=quote.source,
        )
        new_fill = fill.fill_id not in self._applied_fill_ids
        self._apply_fill(fill, persist=True)
        order_status = "partially_filled" if fill_quantity < order.quantity else "filled"
        self.ledger.save_order(self.run_id, order, order_status)
        self.snapshot({quote.symbol: quote}, _after_event=new_fill)
        return fill

    def settle_funding(self, quote: MarketQuote) -> Decimal:
        # The public premium index exposes a current/next funding rate every
        # 15 minutes. It is not evidence that a funding transfer settled.
        # Only accept an explicit, observed settlement timestamp.
        self._validate_quote_order(quote)
        funding_time_ms = quote.funding_time_ms
        position = self._positions.get(quote.symbol)
        if (
            funding_time_ms is None
            or position is None
            or position.quantity == ZERO
            or quote.funding_rate == ZERO
        ):
            self._record_observation(quote.as_of_ms)
            return ZERO
        if self._last_fill_ms.get(quote.symbol, 0) >= funding_time_ms:
            raise PaperValidationError("position at funding settlement is unknown after a later fill")
        funding_id = f"{quote.symbol}:{funding_time_ms}"
        if funding_id in self._applied_funding_ids:
            self._record_observation(quote.as_of_ms)
            return ZERO
        amount = -(position.quantity * quote.mark_price * quote.funding_rate)
        self.ledger.append_funding(self.run_id, quote.symbol, amount, quote.mark_price, quote.funding_rate, funding_time_ms)
        self._applied_funding_ids.add(funding_id)
        self._cash += amount
        self._funding += amount
        self.snapshot({quote.symbol: quote}, _after_event=True)
        return amount

    def snapshot(self, quotes: dict[str, MarketQuote], *, _after_event: bool = False) -> PaperSnapshot:
        marks = self._latest_mark_prices.copy()
        for symbol, quote in quotes.items():
            if symbol != quote.symbol:
                raise PaperValidationError("quote mapping key must match quote symbol")
            self._validate_quote_order(quote)
            marks[symbol] = (quote.mark_price, quote.as_of_ms)
        unrealized = ZERO
        for position in self._positions.values():
            mark = marks.get(position.symbol)
            if mark is None:
                raise PaperValidationError(f"missing real mark price for open position {position.symbol}")
            unrealized += position.quantity * (mark[0] - position.average_price)
        snapshot = PaperSnapshot(
            run_id=self.run_id,
            as_of_ms=max((as_of_ms for _, as_of_ms in marks.values()), default=self.started_at_ms),
            cash=self._cash,
            equity=self._cash + unrealized,
            unrealized_pnl=unrealized,
            realized_pnl=self._realized_pnl,
            fees=self._fees,
            funding=self._funding,
            positions=self.positions,
            mark_prices=tuple(
                (symbol, price, as_of_ms)
                for symbol, (price, as_of_ms) in sorted(marks.items())
            ),
        )
        revision = len(self._applied_fill_ids) + len(self._applied_funding_ids) if _after_event else None
        self.ledger.append_snapshot(snapshot, _event_revision=revision)
        self._latest_mark_prices = marks
        self._record_observation(snapshot.as_of_ms)
        return snapshot

    def observation_status(self, as_of_ms: int) -> ObservationStatus:
        _timestamp(as_of_ms, "as_of_ms")
        elapsed = Decimal(max(0, as_of_ms - self.started_at_ms)) / Decimal(DAY_MS)
        ready = elapsed >= OBSERVATION_DAYS
        return ObservationStatus(
            run_id=self.run_id,
            started_at_ms=self.started_at_ms,
            as_of_ms=as_of_ms,
            elapsed_days=elapsed,
            required_days=OBSERVATION_DAYS,
            ready=ready,
            reason="observation_window_complete" if ready else "observation_window_incomplete",
        )

    def account(self, quotes: dict[str, MarketQuote] | None = None) -> PaperSnapshot:
        return self.snapshot(quotes or {})


class PaperDemoEngine(Protocol):
    def submit(self, order: PaperOrder, quote: MarketQuote) -> PaperFill | None: ...


@dataclass(frozen=True, slots=True)
class ParallelResult:
    order_id: str
    paper_fill: PaperFill | None
    demo_fill: PaperFill | None
    paper_error: str | None
    demo_error: str | None

    @property
    def comparable(self) -> bool:
        return self.paper_error is None and self.demo_error is None


class PaperDemoCoordinator:
    """Run paper and Demo engines on the same observed quote and order."""

    def __init__(self, paper: PaperDemoEngine, demo: PaperDemoEngine, *, enabled: bool = False):
        self.paper = paper
        self.demo = demo
        self.enabled = enabled

    def submit(self, order: PaperOrder, quote: MarketQuote) -> ParallelResult:
        if not self.enabled:
            raise PaperValidationError("paper_demo_parallel_mode_is_disabled")
        paper_fill: PaperFill | None = None
        demo_fill: PaperFill | None = None
        paper_error: str | None = None
        demo_error: str | None = None
        try:
            paper_fill = self.paper.submit(order, quote)
        except Exception as exc:  # noqa: BLE001 - preserve per-leg evidence for comparison
            paper_error = f"{type(exc).__name__}: {exc}"
        try:
            demo_fill = self.demo.submit(order, quote)
        except Exception as exc:  # noqa: BLE001 - preserve per-leg evidence for comparison
            demo_error = f"{type(exc).__name__}: {exc}"
        return ParallelResult(order.order_id, paper_fill, demo_fill, paper_error, demo_error)


__all__ = [
    "MarketQuote",
    "ObservationStatus",
    "PaperDemoCoordinator",
    "PaperFill",
    "PaperOrder",
    "PaperEngine",
    "PaperSnapshot",
    "PaperValidationError",
    "PositionState",
    "SQLitePaperLedger",
]
