"""Immutable, idempotent account event ledger.

The in-memory implementation is useful for deterministic unit tests and the
PostgreSQL implementation deliberately keeps transaction ownership with its
caller.  Events are append-only.  A retry identified by the same stream and
idempotency key returns the original event when its content matches and is
rejected when the content differs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Mapping, Protocol


class IdempotencyConflictError(ValueError):
    """An idempotency key was reused with different event content."""


class ImmutableEventError(ValueError):
    """An event cannot be created because its immutable fields are invalid."""


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(k, str) for k in value):
            raise TypeError("JSON object keys must be strings")
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, tuple):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeError("decimal payload values must be finite")
        return str(value)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, float):
        raise TypeError("floating point payload values are not accepted; encode exact decimals as strings")
    raise TypeError(f"payload value {type(value).__name__} is not JSON serializable")


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_thaw(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class ImmutableEvent:
    event_id: str
    stream: str
    idempotency_key: str
    kind: str
    occurred_at_ms: int
    payload: Mapping[str, Any]
    content_hash: str = field(repr=False)

    @classmethod
    def create(
        cls,
        *,
        stream: str,
        idempotency_key: str,
        kind: str,
        occurred_at_ms: int,
        payload: Mapping[str, Any],
        event_id: str | None = None,
    ) -> "ImmutableEvent":
        if not stream or not idempotency_key or not kind:
            raise ImmutableEventError("stream, idempotency_key and kind are required")
        if not isinstance(occurred_at_ms, int) or isinstance(occurred_at_ms, bool) or occurred_at_ms < 0:
            raise ImmutableEventError("occurred_at_ms must be a non-negative integer")
        if not isinstance(payload, Mapping):
            raise ImmutableEventError("payload must be an object")
        identifier = str(uuid.UUID(event_id)) if event_id else str(uuid.uuid4())
        frozen_payload = _freeze(copy.deepcopy(dict(payload)))
        body = {
            "stream": stream,
            "idempotency_key": idempotency_key,
            "kind": kind,
            "occurred_at_ms": occurred_at_ms,
            "payload": frozen_payload,
        }
        content_hash = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
        return cls(
            event_id=identifier,
            stream=stream,
            idempotency_key=idempotency_key,
            kind=kind,
            occurred_at_ms=occurred_at_ms,
            payload=frozen_payload,
            content_hash=content_hash,
        )

    def as_record(self) -> dict[str, Any]:
        """Return a JSON and database friendly copy of the event."""
        return {
            "event_id": self.event_id,
            "stream": self.stream,
            "idempotency_key": self.idempotency_key,
            "kind": self.kind,
            "occurred_at_ms": self.occurred_at_ms,
            "payload": _thaw(self.payload),
            "content_hash": self.content_hash,
        }


class Ledger(Protocol):
    def append(self, event: ImmutableEvent) -> ImmutableEvent: ...

    def events(self, stream: str) -> tuple[ImmutableEvent, ...]: ...


class MemoryLedger:
    """In-process contract model for the append-only ledger."""

    def __init__(self) -> None:
        self._events_by_key: dict[tuple[str, str], ImmutableEvent] = {}
        self._events_by_id: dict[str, ImmutableEvent] = {}
        self._lock = threading.RLock()

    def append(self, event: ImmutableEvent) -> ImmutableEvent:
        if not isinstance(event, ImmutableEvent):
            raise TypeError("event must be an ImmutableEvent")
        key = (event.stream, event.idempotency_key)
        with self._lock:
            existing = self._events_by_key.get(key)
            if existing is not None:
                if existing.content_hash != event.content_hash:
                    raise IdempotencyConflictError(f"idempotency key already contains different content: {key!r}")
                return existing
            existing_id = self._events_by_id.get(event.event_id)
            if existing_id is not None and (
                existing_id.content_hash != event.content_hash
                or existing_id.stream != event.stream
                or existing_id.idempotency_key != event.idempotency_key
            ):
                raise IdempotencyConflictError(f"event_id already contains different content: {event.event_id!r}")
            if existing_id is not None:
                return existing_id
            self._events_by_key[key] = event
            self._events_by_id[event.event_id] = event
            return event

    def events(self, stream: str) -> tuple[ImmutableEvent, ...]:
        with self._lock:
            return tuple(sorted(
                (e for e in self._events_by_id.values() if e.stream == stream),
                key=lambda event: (event.occurred_at_ms, event.event_id),
            ))


def _from_row(row: Any) -> ImmutableEvent:
    columns = ("event_id", "stream", "idempotency_key", "kind", "occurred_at_ms", "payload", "content_hash")
    values = tuple(row[column] for column in columns) if isinstance(row, Mapping) else tuple(row)
    event_id, stream, idempotency_key, kind, occurred_at_ms, payload, content_hash = values
    event = ImmutableEvent.create(
        event_id=str(event_id), stream=stream, idempotency_key=idempotency_key,
        kind=kind, occurred_at_ms=int(occurred_at_ms), payload=payload,
    )
    if event.content_hash != content_hash.strip():
        raise ImmutableEventError(f"stored event failed content hash verification: {event.event_id!r}")
    return event


class PostgresLedger:
    """PostgreSQL 17 adapter.  The passed connection owns commit/rollback."""

    _columns = "event_id, stream, idempotency_key, kind, occurred_at_ms, payload, content_hash"

    def __init__(self, connection: Any, *, schema: str = "quant_v1") -> None:
        if schema != "quant_v1":
            raise ValueError("the initial ledger adapter is restricted to its isolated quant_v1 schema")
        self.connection = connection
        self.schema = schema

    def append(self, event: ImmutableEvent) -> ImmutableEvent:
        table = f'"{self.schema}"."ledger_events"'
        record = event.as_record()
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} ({self._columns}) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING " + self._columns,
                (
                    record["event_id"],
                    record["stream"],
                    record["idempotency_key"],
                    record["kind"],
                    record["occurred_at_ms"],
                    json.dumps(record["payload"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    record["content_hash"],
                ),
            )
            row = cursor.fetchone()
            if row is not None:
                return _from_row(row)
            cursor.execute(
                f"SELECT {self._columns} FROM {table} WHERE stream=%s AND idempotency_key=%s",
                (event.stream, event.idempotency_key),
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    f"SELECT {self._columns} FROM {table} WHERE event_id=%s",
                    (event.event_id,),
                )
                row = cursor.fetchone()
                if row is not None:
                    raise IdempotencyConflictError(f"event_id already exists: {event.event_id!r}")
            if row is None:
                raise RuntimeError("ledger insert disappeared before it could be read")
        existing = _from_row(row)
        if existing.content_hash != event.content_hash:
            raise IdempotencyConflictError(f"idempotency key already contains different content: {event.stream!r}")
        return existing

    def events(self, stream: str) -> tuple[ImmutableEvent, ...]:
        table = f'"{self.schema}"."ledger_events"'
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {self._columns} FROM {table} WHERE stream=%s ORDER BY occurred_at_ms, event_id",
                (stream,),
            )
            return tuple(_from_row(row) for row in cursor.fetchall())


__all__ = ["IdempotencyConflictError", "ImmutableEvent", "ImmutableEventError", "Ledger", "MemoryLedger", "PostgresLedger"]
