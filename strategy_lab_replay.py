"""Read-only projection of recorded strategy simulation decisions."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from strategy_simulation import _is_active_execution_account


_EVENT_COLUMNS = (
    "sequence_id,event_id,strategy_id,event_type,candle_ms,observed_at_ms,rule_hash,payload"
)
_REPLAY_ID = re.compile(r"[0-9a-f]{64}\.(?:g|0|[1-9][0-9]{0,2})\Z")
_PAIR = re.compile(r"[A-Z0-9]{1,24}/USDT:USDT\Z")
_TIMELINE_CAP = 256
_ORDER_OUTCOMES = {
    "order_filled": "filled",
    "order_cancelled": "cancelled",
    "order_rejected": "blocked",
}
_SKIP_REASONS = {
    "no_signal",
    "breadth_observation_only",
    "session_day_end_no_entry",
    "vwap_session_end_no_entry",
    "no_correlation_regime_trigger",
    "correlation_strength_tied",
}
_METRICS = (
    "edge_bps",
    "cost_bps",
    "net_edge_bps",
    "spread_bps",
    "volume_multiple",
    "book_imbalance_pct",
    "exposure_pct",
)


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    value = event.get("payload")
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str | None:
    return value[:240] if isinstance(value, str) and value.strip() else None


def _decimal(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        return None
    text = str(value)
    if len(text) > 128:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or not -128 <= number.as_tuple().exponent <= 128:
        return None
    return format(number, "f")


def _legs(payload: Mapping[str, Any]) -> list[tuple[int, Mapping[str, Any]]]:
    seen: set[str] = set()
    legs = []
    signals = payload.get("signals")
    if not isinstance(signals, (list, tuple)):
        return legs
    for index, signal in enumerate(signals):
        pair = signal.get("pair") if isinstance(signal, Mapping) else None
        if not isinstance(pair, str) or not _PAIR.fullmatch(pair) or pair in seen:
            continue
        if index >= 1000:
            break
        seen.add(pair)
        legs.append((index, signal))
    return legs


def _atomic(payload: Mapping[str, Any]) -> bool:
    group = payload.get("group")
    return isinstance(group, Mapping) and group.get("atomic") is True


def _target(signal: Mapping[str, Any]) -> int | None:
    value = signal.get("target_side")
    if (
        isinstance(value, (int, float, Decimal))
        and not isinstance(value, bool)
        and value in (-1, 0, 1)
    ):
        return int(value)
    return None


def _step(
    event: Mapping[str, Any],
    *,
    signal: Mapping[str, Any] | None = None,
    index: int | str | None = None,
) -> dict:
    payload = _payload(event) if signal is None else signal
    event_id = event["event_id"]
    return {
        "id": event_id if index is None else f"{event_id}.{index}",
        "kind": event["event_type"],
        "time_ms": event["candle_ms"],
        "observed_at_ms": event["observed_at_ms"],
        "symbol": _text(payload.get("pair")),
        "reason_code": _text(payload.get("reason")),
        "reason_detail": (
            _text(payload.get("blocked_execution_reason"))
            or _text(payload.get("group_rejection_reason"))
        ),
        "order_kind": payload.get("kind") if payload.get("kind") in ("entry", "exit") else None,
        "price": _decimal(payload.get("fill_price")),
        "quantity": _decimal(payload.get("quantity")),
    }


def _pending_identity(payload: Mapping[str, Any]) -> tuple | None:
    order_id, pair, kind = (payload.get(key) for key in ("order_id", "pair", "kind"))
    group_id = payload.get("group_id")
    if (
        not isinstance(order_id, str)
        or not order_id
        or not isinstance(pair, str)
        or kind not in ("entry", "exit")
        or (group_id is not None and not isinstance(group_id, str))
    ):
        return None
    return (order_id, pair, kind, group_id)


def _collect_events(
    decision: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], pairs: set[str], atomic: bool
) -> dict[str | None, list[Mapping[str, Any]]]:
    candle_ms = decision["candle_ms"]
    sequences: dict[str | None, list[Mapping[str, Any]]] = {pair: [] for pair in pairs}
    sequences[None] = []
    pending = set()
    for row in rows:
        payload = _payload(row)
        if (
            row["sequence_id"] <= decision["sequence_id"]
            or row["strategy_id"] != decision["strategy_id"]
            or row["rule_hash"] != decision["rule_hash"]
            or payload.get("rule_hash", decision["rule_hash"]) != decision["rule_hash"]
            or payload.get("strategy_id", decision["strategy_id"]) != decision["strategy_id"]
        ):
            continue
        kind = row["event_type"]
        pair = payload.get("pair")
        if kind == "entry_denied" and row["candle_ms"] == candle_ms:
            if isinstance(pair, str) and pair in pairs:
                sequences[pair].append(row)
            elif (
                pair is None and atomic and payload.get("group") == _payload(decision).get("group")
            ):
                sequences[None].append(row)
            continue
        if (
            not isinstance(pair, str)
            or pair not in pairs
            or payload.get("signal_candle_ms") != candle_ms
        ):
            continue
        order = _pending_identity(payload)
        if order is None or (atomic and (payload.get("atomic") is not True or not order[3])):
            continue
        if kind == "order_submitted" and row["candle_ms"] == candle_ms:
            pending.add(order)
            sequences[pair].append(row)
        elif (
            kind in _ORDER_OUTCOMES
            and order in pending
            and row["candle_ms"] is not None
            and row["candle_ms"] > candle_ms
        ):
            sequences[pair].append(row)
    return sequences


def _leg_outcome(
    signal: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    group_denials: Sequence[Mapping[str, Any]],
    ready: bool,
    complete: bool,
    following_decision: bool,
) -> tuple[str, str | None]:
    reason = _text(signal.get("reason"))
    direction = _target(signal)
    selected_kind = "exit" if direction == 0 else "entry"
    selected = [row for row in events if _payload(row).get("kind") == selected_kind]
    terminals = [row for row in selected if row["event_type"] in _ORDER_OUTCOMES]
    denials = [row for row in events if row["event_type"] == "entry_denied"]
    if group_denials and not selected and not denials:
        return "blocked", _text(_payload(group_denials[-1]).get("reason"))
    if direction in (-1, 1) and denials:
        return "blocked", _text(_payload(denials[-1]).get("reason"))
    if direction is not None and selected:
        if not complete:
            return "unresolved", reason
        order_ids = {_payload(row).get("order_id") for row in selected}
        if len(order_ids) != 1 or len(terminals) > 1:
            return "unresolved", reason
        if not terminals:
            # The next observed batch consumes every pending order before deciding again.
            return ("unresolved" if following_decision else "pending"), reason
        terminal = terminals[0]
        payload = _payload(terminal)
        outcome = _ORDER_OUTCOMES[terminal["event_type"]]
        if outcome == "filled" and payload.get("status") in ("partial", "partially_filled"):
            outcome = "partial"
        return outcome, _text(payload.get("reason")) or reason
    if "target_side" in signal and signal["target_side"] is None:
        if not ready:
            return "unavailable", reason
        if reason in _SKIP_REASONS:
            return "skipped", reason
    return "unresolved", reason


def _metrics(signal: Mapping[str, Any]) -> dict | None:
    evidence = signal.get("evidence")
    if not isinstance(evidence, Mapping):
        return None
    metrics = {key: value for key in _METRICS if (value := _decimal(evidence.get(key))) is not None}
    return metrics or None


def project_decision(
    decision: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    complete: bool = True,
    following_decision: bool = False,
) -> list[dict]:
    """Project each independent leg or one atomic group from ascending ledger facts."""
    payload = _payload(decision)
    atomic = _atomic(payload)
    legs = _legs(payload)
    related = _collect_events(decision, rows, {signal["pair"] for _, signal in legs}, atomic)
    group_denials = related[None]
    entries = []
    for index, signal in legs:
        pair = signal["pair"]
        side = {-1: "short", 1: "long"}.get(_target(signal))
        outcome, reason = _leg_outcome(
            signal,
            related[pair],
            group_denials,
            payload.get("ready") is True,
            complete,
            following_decision,
        )
        entries.append(
            {
                "id": f"{decision['event_id']}.{index}",
                "time_ms": decision["candle_ms"],
                "symbol": pair,
                "side": side,
                "outcome": outcome,
                "reason_code": reason,
                "metrics": _metrics(signal),
                "legs": [],
                "steps": [
                    _step(decision, signal=signal, index=index),
                    *(_step(row) for row in related[pair]),
                ],
            }
        )
    if not atomic:
        return entries
    outcomes = {entry["outcome"] for entry in entries}
    reasons = {entry["reason_code"] for entry in entries}
    if entries:
        outcome = next(iter(outcomes)) if len(outcomes) == 1 else "mixed"
        reason = next(iter(reasons)) if len(reasons) == 1 else None
        steps = [entry["steps"][0] for entry in entries]
    else:
        outcome = "blocked" if group_denials else "unresolved"
        reason = _text(_payload(group_denials[-1]).get("reason")) if group_denials else None
        steps = [_step(decision, index="g")]
    projected_legs = [
        {key: entry[key] for key in ("symbol", "side", "outcome")} for entry in entries
    ]
    symbols = {leg["symbol"] for leg in projected_legs}
    declared = payload["group"].get("legs")
    declared = declared if isinstance(declared, (list, tuple)) else []
    planned = list(
        dict.fromkeys(pair for pair in declared if isinstance(pair, str) and _PAIR.fullmatch(pair))
    )
    projected_legs.extend(
        {"symbol": pair, "side": None, "outcome": "unavailable"}
        for pair in planned
        if pair not in symbols
    )
    signals = payload.get("signals")
    complete_group = (
        len(planned) == len(declared) == 2
        and set(planned) == symbols
        and isinstance(signals, (list, tuple))
        and len(signals) == len(entries)
    )
    if not complete_group and not (group_denials and outcome == "blocked"):
        outcome = "unresolved"
    timeline = sorted(
        (row for events in related.values() for row in events), key=lambda row: row["sequence_id"]
    )
    return [
        {
            "id": f"{decision['event_id']}.g",
            "time_ms": decision["candle_ms"],
            "symbol": None,
            "side": None,
            "outcome": outcome,
            "reason_code": reason,
            "metrics": None,
            "legs": projected_legs,
            "steps": [*steps, *(_step(row) for row in timeline)],
        }
    ]


def list_accounts(store: Any) -> dict:
    """List visible paper accounts without projecting their full balance state."""
    with store._connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rows = conn.execute("""SELECT a.strategy_id,a.definition,a.execution,a.rule_hash,
            a.execution_hash,e.observed_at_ms AS last_decision_at_ms
            FROM strategy_sim_accounts AS a
            LEFT JOIN LATERAL (
                SELECT observed_at_ms FROM strategy_sim_events
                WHERE strategy_id=a.strategy_id AND event_type='decision'
                ORDER BY sequence_id DESC LIMIT 1
            ) AS e ON TRUE
            ORDER BY e.observed_at_ms DESC NULLS LAST,a.strategy_id""").fetchall()
    return {
        "items": [
            {
                "strategy_id": row["strategy_id"],
                "label": (
                    _text(row["definition"].get("label"))
                    or _text(row["definition"].get("name"))
                    or row["strategy_id"]
                ),
                "timeframe": (
                    _text(row["execution"].get("timeframe"))
                    or _text(row["definition"].get("timeframe"))
                    or "5m"
                ),
                "lifecycle": "active" if _is_active_execution_account(row) else "archived",
                "rule_hash": row["rule_hash"],
                "execution_hash": row["execution_hash"],
                "last_decision_at_ms": row["last_decision_at_ms"],
            }
            for row in rows
        ]
    }


def _bounded_batch(
    conn: Any, strategy_id: str, rule_hash: str, decisions: Sequence[Mapping[str, Any]]
) -> tuple[dict, list, bool]:
    # The writer adjudicates pending orders before writing the account's next decision.
    boundaries = conn.execute(
        """SELECT requested.sequence_id, (
        SELECT sequence_id FROM strategy_sim_events WHERE strategy_id = %s
        AND event_type = 'decision' AND sequence_id > requested.sequence_id
        ORDER BY sequence_id LIMIT 1
        ) AS next_sequence FROM unnest(%s::bigint[]) AS requested(sequence_id)""",
        (strategy_id, [row["sequence_id"] for row in decisions]),
    ).fetchall()
    ends = {row["sequence_id"]: row["next_sequence"] for row in boundaries}
    end = ends[decisions[0]["sequence_id"]]
    cap = _TIMELINE_CAP * len(decisions)
    events = conn.execute(
        f"""SELECT {_EVENT_COLUMNS}
        FROM strategy_sim_events WHERE strategy_id=%s AND rule_hash=%s AND sequence_id > %s
        AND (%s::bigint IS NULL OR sequence_id < %s) AND event_type IN
        ('entry_denied','order_submitted','order_filled','order_cancelled','order_rejected')
        ORDER BY sequence_id LIMIT %s""",
        (strategy_id, rule_hash, decisions[-1]["sequence_id"], end, end, cap + 1),
    ).fetchall()
    return ends, events[:cap], len(events) > cap


def list_replays(store: Any, strategy_id: str, *, limit: int, before: int | None) -> dict | None:
    """Read a descending page of decision batches and their immediate order lifecycle."""
    with store._connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        account = conn.execute(
            "SELECT rule_hash FROM strategy_sim_accounts WHERE strategy_id=%s", (strategy_id,)
        ).fetchone()
        if account is None:
            return None
        rule_hash = account["rule_hash"]
        where = "" if before is None else "AND sequence_id < %s"
        params = (
            (strategy_id, rule_hash, limit + 1)
            if before is None
            else (strategy_id, rule_hash, before, limit + 1)
        )
        candidates = conn.execute(
            f"""SELECT {_EVENT_COLUMNS} FROM strategy_sim_events
            WHERE strategy_id=%s AND rule_hash=%s AND event_type = 'decision'
            AND candle_ms IS NOT NULL {where} ORDER BY sequence_id DESC LIMIT %s""",
            params,
        ).fetchall()
        decisions = candidates[:limit]
        if not decisions:
            return {"items": [], "next_before": None}
        ends, events, overflow = _bounded_batch(conn, strategy_id, rule_hash, decisions)

    # Slice each indexed decision interval once; a later account append cannot enter this snapshot.
    by_decision = {}
    index = 0
    for record in reversed(decisions):
        start, end = record["sequence_id"], ends[record["sequence_id"]]
        while index < len(events) and events[index]["sequence_id"] <= start:
            index += 1
        first = index
        while index < len(events) and (end is None or events[index]["sequence_id"] < end):
            index += 1
        complete = not overflow or (end is not None and end <= events[-1]["sequence_id"])
        by_decision[start] = project_decision(
            record, events[first:index], complete=complete, following_decision=end is not None
        )
    return {
        "items": [item for row in decisions for item in by_decision[row["sequence_id"]]],
        "next_before": decisions[-1]["sequence_id"] if len(candidates) > limit else None,
    }


def find_replay_source(store: Any, strategy_id: str, replay_id: str) -> dict | None:
    """Resolve a canonical replay identifier to its original account-scoped clock."""
    if not _REPLAY_ID.fullmatch(replay_id):
        return None
    event_id, member = replay_id.split(".")
    with store._connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        decision = conn.execute(
            """SELECT e.payload,e.candle_ms,e.observed_at_ms,
            COALESCE(NULLIF(BTRIM(a.execution->>'timeframe'),''),
                     NULLIF(BTRIM(a.definition->>'timeframe'),''),'5m') AS timeframe
            FROM strategy_sim_events AS e JOIN strategy_sim_accounts AS a
            ON e.strategy_id=a.strategy_id AND e.rule_hash=a.rule_hash
            WHERE e.strategy_id=%s AND e.event_id=%s AND e.event_type='decision'
            AND e.candle_ms IS NOT NULL""",
            (strategy_id, event_id),
        ).fetchone()
    if decision is None:
        return None
    payload = _payload(decision)
    members = {"g"} if _atomic(payload) else {str(index) for index, _ in _legs(payload)}
    if member not in members:
        return None
    return {key: decision[key] for key in ("observed_at_ms", "candle_ms", "timeframe")}
