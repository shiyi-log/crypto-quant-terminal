"""只用离线快照核验保护条件和本地工作流，不执行交易。"""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from packages.exchange.binance_account import BinanceAccountSnapshot, BinanceOrder, BinancePosition
from packages.execution import OrderIntent, OrderStatus, OrderWorkflow


def position(amount="2", mode="BOTH"):
    return BinancePosition(
        "BTCUSDT", D(amount), D(100), D(105), D(0), None, None, position_side=mode
    )


def stop(**changes):
    return replace(
        BinanceOrder(
            "BTCUSDT",
            "1",
            "sl",
            "NEW",
            "SELL",
            "STOP_MARKET",
            D(2),
            D(0),
            None,
            1000,
            True,
            position_side="BOTH",
            close_position=False,
            stop_price=D(95),
        ),
        **changes,
    )


def account(positions=(), **changes):
    return replace(
        BinanceAccountSnapshot(
            1000,
            D(100),
            D(90),
            D(0),
            positions,
            (),
            (),
            (),
            (),
            False,
            False,
            risk_positions=positions,
            usdt_balance=(D(100), D(90)),
            algo_orders=(),
        ),
        **changes,
    )


def report(snapshot, workflows=(), now=1200):
    from apps.reconciliation.demo import reconcile_demo

    return reconcile_demo(snapshot, workflows, now_ms=now)


def test_flat_account_has_no_protection_requirement_or_complete_ledger():
    result = report(account())
    assert result["status"] == "partial"
    assert result["protection"]["status"] == "not_applicable"
    assert not result["account_reconciliation_complete"] and not result["allow_increase"]
    assert {row["id"]: row["status"] for row in result["items"]} == {
        "balance": "matched",
        "positions": "empty",
        "orders": "empty",
        "workflow_positions": "empty",
        "ledger": "unknown",
    }
    assert "ledger_baseline_missing" in result["issues"]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "covered"),
        ({"side": "BUY"}, "missing"),
        ({"symbol": "ETHUSDT"}, "missing"),
        ({"position_side": "LONG"}, "missing"),
        ({"reduce_only": False}, "missing"),
        ({"status": "CANCELED"}, "missing"),
        ({"order_type": "TAKE_PROFIT_MARKET"}, "missing"),
        ({"orig_qty": D(1)}, "partial"),
        ({"stop_price": None}, "unknown"),
        ({"close_position": True, "reduce_only": False, "orig_qty": D(0)}, "covered"),
        ({"good_till_ms": 1100}, "missing"),
        ({"position_side": None}, "unknown"),
    ],
)
def test_stop_coverage_requires_active_closing_side_mode_and_valid_trigger(changes, expected):
    audit = report(account((position(),), algo_orders=(stop(**changes),)))
    assert audit["protection"]["status"] == expected
    assert not audit["allow_increase"]


def test_hedged_positions_match_by_side_without_netting_workflow_or_protection():
    positions = (position("2", "LONG"), position("-2", "SHORT"))
    long = stop(position_side="LONG", reduce_only=False)
    short = stop(
        position_side="SHORT", side="BUY", stop_price=D(115), reduce_only=False,
        order_id="2", client_order_id="short",
    )
    snapshot = account(positions, risk_positions=positions[::-1], algo_orders=(short, long))
    audit = report(snapshot)
    items = {row["id"]: row for row in audit["items"]}
    assert items["positions"]["status"] == "matched"
    assert items["positions"]["issues"] == []
    assert items["workflow_positions"]["status"] == "unknown"
    assert audit["protection"]["status"] == "covered"
    assert {row["side"]: row["covered_quantity"] for row in audit["protection"]["items"]} == {
        "long": D(2), "short": D(2),
    }
    assert not audit["allow_increase"]
    single = report(replace(snapshot, algo_orders=(short,)))["protection"]
    assert {row["side"]: row["status"] for row in single["items"]} == {
        "long": "missing", "short": "covered",
    }


@pytest.mark.parametrize("positions", [
    (position("2", "LONG"), position("2", "LONG")),
    (position("2", "BOTH"), position("-2", "BOTH")),
    (position("2", "BOTH"), position("-2", "SHORT")),
    (position("2", "LONG"), position("-2", "BOTH")),
    (position("2", "SHORT"),),
])
def test_conflicting_position_modes_cannot_verify_protection(positions):
    audit = report(account(positions))
    item = next(row for row in audit["items"] if row["id"] == "positions")
    assert item["status"] == "mismatch"
    assert "position_mode_mismatch" in item["issues"]
    assert audit["protection"]["status"] == "unknown"
    assert not audit["allow_increase"]


def test_short_hedge_and_partially_filled_regular_stop_cannot_cover_other_leg():
    positions = (position("2", "LONG"), position("-2", "SHORT"))
    short = stop(position_side="SHORT", side="BUY", stop_price=D(115), reduce_only=False)
    long = stop(
        position_side="LONG",
        status="PARTIALLY_FILLED",
        executed_qty=D(1),
        order_id="2",
        client_order_id="other",
    )
    result = report(account(positions, open_orders=(long,), algo_orders=(short,)))
    coverage = result["protection"]
    assert coverage["status"] == "partial"
    assert [row["status"] for row in coverage["items"]] == ["partial", "covered"]


@pytest.mark.parametrize("extra_qty, expected", [("1", "covered"), ("2", "unknown")])
def test_distinct_regular_and_algo_stops_must_not_exceed_the_position(extra_qty, expected):
    regular = stop(orig_qty=D(1))
    algo = stop(order_id="2", client_order_id="sl-2", orig_qty=D(extra_qty))
    snapshot = account((position(),), open_orders=(regular,), algo_orders=(algo,))
    protection = report(snapshot)["protection"]
    assert protection["status"] == expected
    assert protection["items"][0]["status"] == expected
    assert protection["items"][0]["covered_quantity"] == D(1) + D(extra_qty)


def test_duplicate_or_unknown_evidence_never_means_missing_or_fully_covered():
    for orders in (None, (stop(orig_qty=D(1)),) * 2):
        audit = report(account((position(),), algo_orders=orders))
        assert audit["protection"]["status"] == "unknown"
    for snapshot in (account(risk_positions=None), account((position(),), risk_positions=())):
        assert report(snapshot)["protection"]["status"] == "unknown"
    for now in (999, 61001):
        audit = report(account((position(),), algo_orders=(stop(),)), now=now)
        assert audit["status"] == "unknown"
        assert audit["protection"]["status"] == "unknown"


def test_balance_positions_and_local_orders_are_independently_compared():
    workflow = OrderWorkflow(
        OrderIntent("local", "BTCUSDT", "BUY", D(2), D(1), D(95), 500, 3000),
        OrderStatus.LIMIT_OPEN,
        venue_order_id="8",
        last_observed_at_ms=900,
    )
    order = stop(
        order_id="8", client_order_id="local", side="BUY", order_type="LIMIT", reduce_only=False
    )
    result = report(account(open_orders=(order,)), (workflow,))
    assert next(row for row in result["items"] if row["id"] == "orders")["status"] == "matched"
    result = report(
        account(
            (position(),),
            risk_positions=(),
            usdt_balance=(D(89), D(90)),
            open_orders=(replace(order, order_id="9", orig_qty=D(3)),),
        ),
        (workflow,),
    )
    assert result["status"] == "mismatch"
    assert {
        "order_quantity_mismatch",
        "order_id_mismatch",
        "wallet_balance_mismatch",
        "position_missing_side",
    } <= set(result["issues"])
    assert "local" not in repr(result["items"])
    assert report(account(), (workflow,))["status"] == "mismatch"
    assert report(account(open_orders=(order,)))["status"] == "mismatch"


@pytest.mark.parametrize(
    ("snapshot", "workflows", "expected"),
    [
        (account(), None, "unknown"),
        (account(usdt_balance=None), (), "unknown"),
        (account(risk_positions=None), (), "unknown"),
        (account(usdt_balance=(D(89), D(90))), None, "mismatch"),
    ],
)
def test_missing_comparisons_are_unknown_unless_a_difference_is_confirmed(
    snapshot, workflows, expected
):
    result = report(snapshot, workflows=workflows)
    assert result["status"] == expected
    assert not result["account_reconciliation_complete"] and not result["allow_increase"]


def test_incomplete_or_unavailable_workflows_history_and_queries_stay_unknown():
    result = report(
        account(fills_truncated=True, income_truncated=True, usdt_balance=None, algo_orders=None),
        workflows=None,
    )
    assert {
        "account_history_truncated",
        "workflow_store_unavailable",
        "balance_query_unavailable",
        "algo_orders_unavailable",
    } <= set(result["issues"])
    assert result["status"] == "unknown"
    assert not result["account_reconciliation_complete"]
    assert result["protection"]["status"] == "unknown"


@pytest.mark.parametrize("second_symbol, expected", [("ETHUSDT", "matched"), ("BTCUSDT", "unknown")])
def test_workflow_fill_ids_are_unique_within_the_same_symbol(second_symbol, expected):
    from packages.execution import FillEvidence

    fill = FillEvidence(
        fill_id="trade-1", quantity=D(1), expected_price=D(100), actual_price=D(100),
        fee=D(0), funding_fee=D(0), realized_pnl=D(0), occurred_at_ms=700,
    )
    workflows = tuple(
        OrderWorkflow(
            OrderIntent(key, symbol, "BUY", D(1), D(1), D(100), 500, 3000),
            OrderStatus.FILLED, executed_quantity=D(1), average_price=D(100), fills=(fill,),
        )
        for key, symbol in (("a", "BTCUSDT"), ("b", second_symbol))
    )
    positions = ((position(),) if second_symbol == "BTCUSDT" else
                 (position("1"), replace(position("1"), symbol=second_symbol)))
    result = report(account(positions), workflows)
    assert next(row for row in result["items"] if row["id"] == "workflow_positions")["status"] == expected
