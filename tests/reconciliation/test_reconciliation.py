from decimal import Decimal

from packages.reconciliation import (
    BalanceSnapshot,
    OrderSnapshot,
    PositionSnapshot,
    ReconciliationState,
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
