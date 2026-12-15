from dataclasses import replace
from decimal import Decimal

import pytest

from packages.reconciliation import (
    BalanceSnapshot,
    OrderSnapshot,
    PositionSnapshot,
    ReconciliationState,
    reconcile_account,
    reconcile_balances,
    reconcile_orders,
    reconcile_positions,
)


def order(status="OPEN", *, observed=9_950, filled="0"):
    return OrderSnapshot(
        client_order_id="o-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        executed_quantity=Decimal(filled),
        status=status,
        observed_at_ms=observed,
        venue_order_id="v-1",
    )


def test_matching_orders_are_reconciled_and_can_open():
    report = reconcile_orders([order()], [order()], as_of_ms=10_000, max_age_ms=100)
    assert report.state is ReconciliationState.RECONCILED
    assert report.allow_increase
    assert report.as_checks()["orders_reconciled"]


def test_order_unknown_status_is_unknown_and_blocks_opening():
    report = reconcile_orders([order()], [order("UNKNOWN")], as_of_ms=10_000, max_age_ms=100)
    assert report.state is ReconciliationState.UNKNOWN
    assert not report.allow_increase
    assert any(issue.code == "order_status_unknown" for issue in report.issues)


def test_missing_order_and_stale_evidence_are_explicit():
    report = reconcile_orders([order(observed=1)], [], as_of_ms=10_000, max_age_ms=100)
    assert report.state is ReconciliationState.UNRECONCILED
    assert not report.fresh
    assert not report.complete
    assert {issue.code for issue in report.issues} >= {"stale_observation", "local_order_missing_venue"}


def test_balances_compare_wallet_and_available_values():
    local = [BalanceSnapshot("USDT", Decimal("1000"), Decimal("900"), 9_900)]
    venue = [BalanceSnapshot("USDT", Decimal("1000.000000001"), Decimal("900"), 9_900)]
    report = reconcile_balances(local, venue, as_of_ms=10_000, max_age_ms=200)
    assert report.reconciled
    mismatch = reconcile_balances(
        local,
        [BalanceSnapshot("USDT", Decimal("1001"), Decimal("900"), 9_900)],
        as_of_ms=10_000,
        max_age_ms=200,
    )
    assert mismatch.state is ReconciliationState.UNRECONCILED
    assert any(issue.code == "wallet_balance_mismatch" for issue in mismatch.issues)


def test_positions_detect_quantity_and_entry_mismatch():
    local = [PositionSnapshot("BTCUSDT", "long", Decimal("1"), Decimal("100"), 9_900)]
    venue = [PositionSnapshot("BTCUSDT", "long", Decimal("0.9"), Decimal("101"), 9_900)]
    report = reconcile_positions(local, venue, as_of_ms=10_000, max_age_ms=200)
    assert report.state is ReconciliationState.UNRECONCILED
    assert {issue.code for issue in report.issues} >= {"position_quantity_mismatch", "position_entry_mismatch"}


def test_empty_snapshots_without_timestamps_are_unknown():
    report = reconcile_orders([], [], as_of_ms=10_000)
    assert report.state is ReconciliationState.UNKNOWN
    assert not report.fresh


@pytest.mark.parametrize(
    ("compare", "snapshot"),
    [
        (reconcile_orders, order()),
        (reconcile_balances, BalanceSnapshot("USDT", Decimal("1000"), Decimal("900"), 9_950)),
        (reconcile_positions, PositionSnapshot("BTCUSDT", "long", Decimal(1), Decimal(100), 9_950)),
    ],
)
@pytest.mark.parametrize("side", ["local", "venue"])
@pytest.mark.parametrize(
    ("timestamp", "code"),
    [
        (9_899, "stale_observation"),
        (10_001, "observation_from_future"),
        (None, "observation_time_unknown"),
    ],
)
def test_each_observation_must_be_fresh(compare, snapshot, side, timestamp, code):
    bad = replace(snapshot, observed_at_ms=timestamp)
    local, venue = (bad, snapshot) if side == "local" else (snapshot, bad)
    report = compare(iter([local]), iter([venue]), as_of_ms=10_000, max_age_ms=100)
    assert not report.allow_increase
    assert not report.fresh
    assert not report.as_checks()["data_fresh"]
    assert [issue.code for issue in report.issues] == [code]


@pytest.mark.parametrize("venue_timestamp", [9_950, 10_001])
def test_all_time_errors_survive_aggregation_with_newer_evidence(venue_timestamp):
    usdt = BalanceSnapshot("USDT", Decimal("1000"), Decimal("900"), 9_950)
    usdc = replace(usdt, asset="USDC")
    position = PositionSnapshot("BTCUSDT", "long", Decimal(1), Decimal(100), 9_950)
    report = reconcile_account(
        local_orders=[order()],
        venue_orders=[order()],
        local_balances=[replace(usdt, observed_at_ms=9_899), usdc],
        venue_balances=[usdt, replace(usdc, observed_at_ms=venue_timestamp)],
        local_positions=[position],
        venue_positions=[position],
        as_of_ms=10_000,
        max_age_ms=100,
    )
    assert not report.allow_increase
    assert not report.fresh
    assert not report.as_checks()["balances_reconciled"]
    assert report.observed_at_ms == 9_899
    errors = {("stale_observation", "USDT")}
    if venue_timestamp > 10_000:
        errors.add(("observation_from_future", "USDC"))
    assert {(issue.code, issue.key) for issue in report.issues} == errors


def test_valid_observations_at_both_age_boundaries_are_fresh():
    report = reconcile_orders(
        [order(observed=9_900)], [order(observed=10_000)], as_of_ms=10_000, max_age_ms=100
    )
    assert report.allow_increase
    assert report.observed_at_ms == 9_900


def test_duplicate_does_not_hide_stale_observation():
    report = reconcile_orders(
        [order(), order(observed=1)], [order()], as_of_ms=10_000, max_age_ms=100
    )
    assert not report.fresh
    assert {issue.code for issue in report.issues} == {"duplicate_snapshot_key", "stale_observation"}
