from __future__ import annotations

import pytest

from packages.ledger import (
    IdempotencyConflictError,
    ImmutableEvent,
    MemoryLedger,
)


def make_event(*, payload: dict, event_id: str = "00000000-0000-0000-0000-000000000001") -> ImmutableEvent:
    return ImmutableEvent.create(
        event_id=event_id,
        stream="account-1",
        idempotency_key="fill-1",
        kind="fill.recorded",
        occurred_at_ms=1_700_000_000_000,
        payload=payload,
    )


def test_retry_with_same_idempotency_key_and_content_reuses_original_event() -> None:
    ledger = MemoryLedger()
    first = make_event(payload={"symbol": "BTCUSDT", "quantity": "0.01"})
    retry = make_event(
        payload={"symbol": "BTCUSDT", "quantity": "0.01"},
        event_id="00000000-0000-0000-0000-000000000002",
    )

    assert ledger.append(first) == first
    assert ledger.append(retry) == first
    assert list(ledger.events("account-1")) == [first]


def test_same_idempotency_key_with_changed_content_is_rejected() -> None:
    ledger = MemoryLedger()
    ledger.append(make_event(payload={"symbol": "BTCUSDT", "quantity": "0.01"}))

    with pytest.raises(IdempotencyConflictError):
        ledger.append(make_event(payload={"symbol": "BTCUSDT", "quantity": "0.02"}))


def test_event_is_immutable_and_payload_is_canonicalized() -> None:
    event = make_event(payload={"b": 2, "a": 1})

    with pytest.raises((AttributeError, TypeError)):
        event.kind = "changed"  # type: ignore[misc]
    assert event.payload == {"a": 1, "b": 2}
    assert len(event.content_hash) == 64


def test_event_rejects_non_utc_or_non_finite_timestamp() -> None:
    with pytest.raises(ValueError):
        ImmutableEvent.create(
            event_id="00000000-0000-0000-0000-000000000003",
            stream="account-1",
            idempotency_key="bad-time",
            kind="event",
            occurred_at_ms=-1,
            payload={},
        )


def test_reusing_event_id_for_another_stream_or_key_is_rejected() -> None:
    ledger = MemoryLedger()
    ledger.append(make_event(payload={"symbol": "BTCUSDT", "quantity": "0.01"}))
    conflicting = ImmutableEvent.create(
        event_id="00000000-0000-0000-0000-000000000001",
        stream="account-2",
        idempotency_key="fill-2",
        kind="fill.recorded",
        occurred_at_ms=1_700_000_000_000,
        payload={"symbol": "BTCUSDT", "quantity": "0.01"},
    )

    with pytest.raises(IdempotencyConflictError):
        ledger.append(conflicting)


def test_payload_rejects_binary_float_money_values() -> None:
    with pytest.raises(TypeError, match="encode exact decimals as strings"):
        make_event(payload={"fee": 0.1})


def test_payload_cannot_be_mutated_through_nested_values() -> None:
    original = {"costs": {"fee": "0.100000000000000001"}, "flags": ["maker"]}
    event = make_event(payload=original)
    original["costs"]["fee"] = "0"

    assert event.payload["costs"]["fee"] == "0.100000000000000001"
    with pytest.raises(TypeError):
        event.payload["costs"]["fee"] = "0"  # type: ignore[index]
