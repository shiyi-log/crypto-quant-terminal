"""Replay a recorded decision as an isolated, attributable lifecycle."""

from contextlib import contextmanager

import pytest

from tests.test_research_ledger_postgres import store as isolated_postgres_fixture


BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
BAR = 300_000
STRATEGY = "s01_100x_maker"
RULE_HASH = "a" * 64
replay_postgres_store = isolated_postgres_fixture


def event(sequence, kind, payload, *, candle=BAR, strategy=STRATEGY, rule_hash=RULE_HASH):
    return {
        "sequence_id": sequence,
        "event_id": f"{sequence:064x}",
        "strategy_id": strategy,
        "event_type": kind,
        "candle_ms": candle,
        "observed_at_ms": candle + BAR + 7,
        "rule_hash": rule_hash,
        "data_fingerprint": "e" * 64,
        "payload": dict(payload, strategy_id=strategy),
    }


def decision(*legs, sequence=1, candle=BAR, group=None, ready=True):
    return event(
        sequence, "decision", {"signals": legs, "group": group, "ready": ready}, candle=candle
    )


def signal(pair=BTC, target=1, reason="breakout", **evidence):
    return {"pair": pair, "target_side": target, "reason": reason, "evidence": evidence}


def order(pair=BTC, identity="entry", kind="entry", **kwargs):
    return {"pair": pair, "order_id": identity, "kind": kind, "signal_candle_ms": BAR, **kwargs}


def test_entry_uses_next_bar_fill_and_ignores_unrelated_orders():
    from strategy_lab_replay import project_decision

    origin = decision(signal(edge_bps="12.250", cost_bps=0, assumed_cost=99))
    steps = [
        event(2, "order_submitted", order()),
        event(
            3,
            "order_filled",
            order(identity="forced", kind="exit", fill_price="900"),
            candle=2 * BAR,
        ),
        event(4, "order_filled", order(fill_price="50121.023", quantity="0.00500"), candle=2 * BAR),
    ]

    (replay,) = project_decision(origin, steps)

    assert replay["id"] == f"{1:064x}.0"
    assert replay["outcome"] == "filled"
    assert replay["metrics"] == {"edge_bps": "12.250", "cost_bps": "0"}
    assert [step["kind"] for step in replay["steps"]] == [
        "decision",
        "order_submitted",
        "order_filled",
    ]
    assert replay["steps"][-1] == {
        "id": f"{4:064x}",
        "kind": "order_filled",
        "symbol": BTC,
        "order_kind": "entry",
        "time_ms": 2 * BAR,
        "observed_at_ms": 3 * BAR + 7,
        "quantity": "0.00500",
        "price": "50121.023",
        "reason_code": None,
        "reason_detail": None,
    }


def test_reverse_signal_remains_blocked_even_when_its_exit_fills():
    from strategy_lab_replay import project_decision

    origin = decision(signal(target=-1))
    rows = [
        event(2, "entry_denied", {"pair": BTC, "reason": "execution_disabled"}),
        event(3, "order_submitted", order(identity="exit", kind="exit")),
        event(4, "order_filled", order(identity="exit", kind="exit"), candle=2 * BAR),
    ]

    (replay,) = project_decision(origin, rows)

    assert replay["side"] == "short"
    assert replay["outcome"] == "blocked"
    assert replay["reason_code"] == "execution_disabled"
    assert replay["steps"][-1]["order_kind"] == "exit"


def test_a_direction_stored_as_a_json_number_keeps_the_fill():
    from strategy_lab_replay import project_decision

    origin = decision(signal(target=1.0))
    (replay,) = project_decision(
        origin,
        [event(2, "order_submitted", order()), event(3, "order_filled", order(), candle=2 * BAR)],
    )

    assert (replay["side"], replay["outcome"]) == ("long", "filled")


def test_explicit_exit_is_replayed_and_gap_cancellation_preserves_reason():
    from strategy_lab_replay import project_decision

    origin = decision(signal(target=0, reason="holding_period_elapsed"))
    rows = [
        event(2, "order_submitted", order(identity="exit", kind="exit")),
        event(
            3,
            "order_cancelled",
            order(identity="exit", kind="exit", reason="gap_cancel"),
            candle=8 * BAR,
        ),
    ]

    (replay,) = project_decision(origin, rows)

    assert replay["outcome"] == "cancelled"
    assert replay["reason_code"] == "gap_cancel"
    assert replay["steps"][-1]["time_ms"] == 8 * BAR


@pytest.mark.parametrize(
    ("target", "reason", "ready", "outcome"),
    [
        (None, "no_signal", True, "skipped"),
        (None, "warmup_incomplete", False, "unavailable"),
        (None, "unrecognized_engine_reason", True, "unresolved"),
        (1, "breakout", True, "unresolved"),
    ],
)
def test_absence_of_order_is_not_uniformly_a_skip(target, reason, ready, outcome):
    from strategy_lab_replay import project_decision

    (replay,) = project_decision(decision(signal(target=target, reason=reason), ready=ready), [])

    assert replay["outcome"] == outcome
    assert replay["reason_code"] == reason
    assert replay["metrics"] is None


def test_order_terminal_event_requires_matching_pair_account_rule_and_signal_candle():
    from strategy_lab_replay import project_decision

    rows = [
        event(2, "order_submitted", order()),
        event(3, "order_filled", order(pair=ETH), candle=2 * BAR),
        event(4, "order_filled", order(), candle=2 * BAR, strategy="another_strategy"),
        event(5, "order_filled", order(), candle=2 * BAR, rule_hash="0" * 64),
        event(6, "order_filled", {**order(), "signal_candle_ms": 0}, candle=2 * BAR),
    ]

    (replay,) = project_decision(decision(signal()), rows)

    assert replay["outcome"] == "pending"
    assert [step["kind"] for step in replay["steps"]] == ["decision", "order_submitted"]


def test_missing_terminal_evidence_after_a_later_decision_is_unresolved():
    from strategy_lab_replay import project_decision

    origin = decision(signal())
    no_candle = dict(event(3, "order_filled", order(), candle=2 * BAR), candle_ms=None)
    rows = [event(2, "order_submitted", order()), no_candle]

    (replay,) = project_decision(origin, rows, following_decision=True)

    assert replay["outcome"] == "unresolved"
    assert [step["kind"] for step in replay["steps"]] == ["decision", "order_submitted"]


def test_atomic_group_projects_one_replay_with_independent_leg_outcomes():
    from strategy_lab_replay import project_decision

    origin = decision(signal(), signal(ETH, -1), group={"atomic": True, "legs": [BTC, ETH]})
    btc = order(group_id="linked", atomic=True)
    eth = order(ETH, "second", group_id="linked", atomic=True)
    rows = [
        event(2, "order_submitted", btc),
        event(3, "order_submitted", eth),
        event(4, "order_filled", btc, candle=2 * BAR),
        event(5, "order_rejected", {**eth, "reason": "zero_sizing"}, candle=2 * BAR),
    ]

    (replay,) = project_decision(origin, rows)

    assert replay["id"] == f"{1:064x}.g"
    assert replay["outcome"] == "mixed"
    assert replay["legs"] == [
        {"symbol": BTC, "side": "long", "outcome": "filled"},
        {"symbol": ETH, "side": "short", "outcome": "blocked"},
    ]


@pytest.mark.parametrize("members", [(BTC, ETH), (BTC, BTC)])
def test_atomic_group_cannot_be_filled_if_it_does_not_project_both_planned_legs(members):
    from strategy_lab_replay import project_decision

    origin = decision(signal(), group={"atomic": True, "legs": list(members)})
    btc = order(group_id="linked", atomic=True)
    rows = [event(2, "order_submitted", btc), event(3, "order_filled", btc, candle=2 * BAR)]

    (replay,) = project_decision(origin, rows)

    assert replay["outcome"] == "unresolved"
    assert replay["legs"][0]["outcome"] == "filled"
    if members == (BTC, ETH):
        assert replay["legs"][1] == {"symbol": ETH, "side": None, "outcome": "unavailable"}


def account(identity=STRATEGY):
    return {
        "strategy_id": identity,
        "definition": {"label": "突破"},
        "execution": {"leverage": 100, "timeframe": "5m"},
        "rule_hash": RULE_HASH,
        "execution_hash": "f" * 64,
        "last_decision_at_ms": 900_007,
    }


class ReplayStore:
    """Test double at the PostgreSQL boundary with explicit configured responses."""

    def __init__(self, responses):
        self.responses = iter(responses)

    @contextmanager
    def _connection(self):
        yield self
        assert next(self.responses, None) is None

    def execute(self, query, params=()):
        expected, expected_params, result = next(self.responses)
        assert expected in " ".join(query.split())
        assert params == expected_params
        return result


class Rows:
    def __init__(self, *values):
        self.values = values

    def fetchone(self):
        return next(iter(self.values), None)

    def fetchall(self):
        return list(self.values)


def read_only():
    return ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY", (), Rows())


def test_accounts_lists_active_and_archived_paper_accounts_with_last_decision_timestamp():
    from strategy_lab_replay import list_accounts

    archived = account("s01_100x")
    archived["execution"].pop("timeframe")
    archived["definition"]["timeframe"] = "1h"
    store = ReplayStore(
        [read_only(), ("FROM strategy_sim_accounts", (), Rows(account(), archived))]
    )

    assert list_accounts(store)["items"] == [
        {
            "strategy_id": STRATEGY,
            "label": "突破",
            "timeframe": "5m",
            "lifecycle": "active",
            "rule_hash": RULE_HASH,
            "execution_hash": "f" * 64,
            "last_decision_at_ms": 900_007,
        },
        {
            "strategy_id": "s01_100x",
            "label": "突破",
            "timeframe": "1h",
            "lifecycle": "archived",
            "rule_hash": RULE_HASH,
            "execution_hash": "f" * 64,
            "last_decision_at_ms": 900_007,
        },
    ]


def test_source_lookup_rejects_out_of_range_and_noncanonical_leg_ids():
    from strategy_lab_replay import find_replay_source

    origin = dict(decision(signal()), timeframe="5m")
    event_id = origin["event_id"]
    for suffix in ("0", "1", "g"):
        store = ReplayStore(
            [
                read_only(),
                ("FROM strategy_sim_events", (STRATEGY, event_id), Rows(origin)),
            ]
        )
        actual = find_replay_source(store, STRATEGY, f"{event_id}.{suffix}")
        if suffix == "0":
            assert actual == {"observed_at_ms": 600_007, "candle_ms": BAR, "timeframe": "5m"}
        else:
            assert actual is None
    assert find_replay_source(ReplayStore([]), STRATEGY, f"{event_id}.00") is None


def test_page_limit_counts_decisions_and_cursor_uses_the_oldest_page_anchor():
    from strategy_lab_replay import list_replays

    newest = decision(signal(target=None, reason="no_signal"), signal(ETH), sequence=31)
    extra = decision(signal(), sequence=22)
    store = ReplayStore(
        [
            read_only(),
            ("FROM strategy_sim_accounts", (STRATEGY,), Rows(account())),
            ("event_type = 'decision'", (STRATEGY, RULE_HASH, 40, 2), Rows(newest, extra)),
            (
                "event_type = 'decision'",
                (STRATEGY, [31]),
                Rows({"sequence_id": 31, "next_sequence": 37}),
            ),
            ("FROM strategy_sim_events", (STRATEGY, RULE_HASH, 31, 37, 37, 257), Rows()),
        ]
    )

    results = list_replays(store, STRATEGY, limit=1, before=40)

    assert results["next_before"] == 31
    assert [row["id"] for row in results["items"]] == [f"{31:064x}.0", f"{31:064x}.1"]


def test_postgres_pagination_preserves_the_full_prior_lifecycle(replay_postgres_store):
    from strategy_lab_replay import find_replay_source, list_accounts, list_replays

    store = replay_postgres_store
    other = "s02_100x_maker"
    with store._connection() as conn:
        for strategy in (STRATEGY, other):
            spec = account(strategy)
            if strategy == STRATEGY:
                spec["execution"].pop("timeframe")
                spec["definition"]["timeframe"] = "1h"
            conn.execute(
                """INSERT INTO strategy_sim_accounts
                (strategy_id,rule_hash,execution_hash,definition,execution,initial_capital,state)
                VALUES (%s,%s,%s,%s,%s,10000,%s)""",
                (
                    strategy,
                    RULE_HASH,
                    spec["execution_hash"],
                    store._json(spec["definition"]),
                    store._json(spec["execution"]),
                    store._json({}),
                ),
            )
        for row in (
            decision(signal()),
            event(2, "order_submitted", order()),
            event(3, "decision", {"signals": [signal()]}, strategy=other),
            event(4, "order_filled", order(fill_price="101.3"), candle=2 * BAR),
            decision(signal(target=None, reason="no_signal"), sequence=5, candle=2 * BAR),
        ):
            conn.execute(
                """INSERT INTO strategy_sim_events
                (event_id,strategy_id,event_type,candle_ms,observed_at_ms,rule_hash,data_fingerprint,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    *[
                        row[key]
                        for key in (
                            "event_id",
                            "strategy_id",
                            "event_type",
                            "candle_ms",
                            "observed_at_ms",
                            "rule_hash",
                            "data_fingerprint",
                        )
                    ],
                    store._json(row["payload"]),
                ),
            )

    latest = list_replays(store, STRATEGY, limit=1, before=None)
    assert latest["next_before"] == 5
    assert [r["outcome"] for r in latest["items"]] == ["skipped"]
    older = list_replays(store, STRATEGY, limit=1, before=latest["next_before"])
    assert older["next_before"] is None
    (result,) = older["items"]
    assert result["outcome"] == "filled"
    assert result["steps"][-1]["price"] == "101.3"
    assert find_replay_source(store, STRATEGY, result["id"]) == {
        "candle_ms": BAR,
        "observed_at_ms": 600_007,
        "timeframe": "1h",
    }
    assert find_replay_source(store, other, result["id"]) is None
    assert [row["strategy_id"] for row in list_accounts(store)["items"]] == [STRATEGY, other]
