"""Read-only reconciliation contracts for paper and future venue adapters.

The functions in this module compare two already collected snapshots. They do
not fetch private account data and never mutate either snapshot. Unknown or
stale evidence is represented explicitly so callers can stop opening exposure.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Iterable


class ReconciliationState(StrEnum):
    RECONCILED = "reconciled"
    UNRECONCILED = "unreconciled"
    UNKNOWN = "unknown"


class IssueSeverity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True, slots=True)
class ReconciliationIssue:
    code: str
    message: str
    severity: IssueSeverity = IssueSeverity.ERROR
    key: str | None = None


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    client_order_id: str
    symbol: str
    side: str
    quantity: Decimal
    executed_quantity: Decimal
    status: str
    observed_at_ms: int
    venue_order_id: str | None = None


@dataclass(frozen=True, slots=True)
class BalanceSnapshot:
    asset: str
    wallet_balance: Decimal
    available_balance: Decimal
    observed_at_ms: int


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    symbol: str
    side: str
    quantity: Decimal
    entry_price: Decimal | None
    observed_at_ms: int


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    state: ReconciliationState
    observed_at_ms: int | None
    fresh: bool
    complete: bool
    issues: tuple[ReconciliationIssue, ...] = ()
    scope: str = "all"

    @property
    def reconciled(self) -> bool:
        return self.state is ReconciliationState.RECONCILED

    @property
    def allow_increase(self) -> bool:
        return self.reconciled and self.fresh and self.complete

    def as_checks(self) -> dict[str, bool]:
        """Map the report to the operational checks consumed by the risk gate."""
        checks = {
            "orders_reconciled": False,
            "balances_reconciled": False,
            "positions_reconciled": False,
            "ledger_reconciled": False,
            "data_fresh": self.fresh,
            "data_complete": self.complete,
        }
        if self.scope == "all":
            for key in ("orders_reconciled", "balances_reconciled", "positions_reconciled"):
                checks[key] = self.reconciled
        elif self.scope in {"orders", "balances", "positions"}:
            checks[f"{self.scope}_reconciled"] = self.reconciled
        return checks


def _valid_ms(value: int | None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_decimal(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= Decimal("0")


def _freshness(
    local: tuple[OrderSnapshot | BalanceSnapshot | PositionSnapshot, ...],
    venue: tuple[OrderSnapshot | BalanceSnapshot | PositionSnapshot, ...],
    *,
    as_of_ms: int | None,
    max_age_ms: int,
) -> tuple[int | None, bool, list[ReconciliationIssue]]:
    """Check every raw observation before duplicate or invalid keys are discarded."""
    if not _valid_ms(max_age_ms):
        raise ValueError("max_age_ms must be a non-negative integer")
    issues: list[ReconciliationIssue] = []
    if not local and not venue:
        issues.append(
            ReconciliationIssue("observation_time_unknown", "observation timestamp is missing")
        )
    valid_clock = _valid_ms(as_of_ms)
    if not valid_clock:
        issues.append(
            ReconciliationIssue(
                "reconciliation_time_unknown", "reconciliation timestamp is missing"
            )
        )

    timestamps: list[int] = []
    for source, rows in (("local", local), ("venue", venue)):
        for row in rows:
            if isinstance(row, OrderSnapshot):
                key = row.client_order_id
            elif isinstance(row, BalanceSnapshot):
                key = row.asset
            else:
                key = f"{row.symbol}:{row.side}"
            if not _valid_ms(row.observed_at_ms):
                issues.append(
                    ReconciliationIssue(
                        "observation_time_unknown",
                        f"{source} observation timestamp is missing",
                        key=key,
                    )
                )
                continue
            timestamps.append(row.observed_at_ms)
            if not valid_clock:
                continue
            age = as_of_ms - row.observed_at_ms
            if age < 0:
                issues.append(
                    ReconciliationIssue(
                        "observation_from_future",
                        f"{source} observation is newer than reconciliation time",
                        key=key,
                    )
                )
            elif age > max_age_ms:
                issues.append(
                    ReconciliationIssue(
                        "stale_observation",
                        f"{source} observation age {age}ms exceeds {max_age_ms}ms",
                        key=key,
                    )
                )
    # The report expires when its oldest observation expires.
    oldest = min(timestamps, default=None) if len(timestamps) == len(local) + len(venue) else None
    return oldest, not issues, issues


def _index(items: Iterable[object], key_name: str) -> tuple[dict[str, object], list[ReconciliationIssue]]:
    indexed: dict[str, object] = {}
    issues: list[ReconciliationIssue] = []
    for item in items:
        key = getattr(item, key_name, None)
        if not isinstance(key, str) or not key:
            issues.append(ReconciliationIssue("invalid_snapshot_key", f"missing {key_name}"))
            continue
        if key in indexed:
            issues.append(ReconciliationIssue("duplicate_snapshot_key", f"duplicate {key_name}: {key}", key=key))
            continue
        indexed[key] = item
    return indexed, issues


def reconcile_orders(
    local: Iterable[OrderSnapshot],
    venue: Iterable[OrderSnapshot],
    *,
    as_of_ms: int | None,
    max_age_ms: int = 60_000,
) -> ReconciliationReport:
    """Compare local order intent/state with a supplied venue snapshot."""
    local, venue = tuple(local), tuple(venue)
    observed_at, fresh, issues = _freshness(local, venue, as_of_ms=as_of_ms, max_age_ms=max_age_ms)
    local_rows, local_issues = _index(local, "client_order_id")
    venue_rows, venue_issues = _index(venue, "client_order_id")
    issues.extend(local_issues)
    issues.extend(venue_issues)
    complete = True
    for key in sorted(set(local_rows) | set(venue_rows)):
        left = local_rows.get(key)
        right = venue_rows.get(key)
        if left is None:
            issues.append(ReconciliationIssue("venue_order_unexpected", "venue order has no local intent", key=key))
            complete = False
            continue
        if right is None:
            issues.append(ReconciliationIssue("local_order_missing_venue", "local order has no venue evidence", key=key))
            complete = False
            continue
        assert isinstance(left, OrderSnapshot) and isinstance(right, OrderSnapshot)
        if left.symbol != right.symbol or left.side != right.side:
            issues.append(ReconciliationIssue("order_identity_mismatch", "symbol or side differs", key=key))
        if left.quantity != right.quantity:
            issues.append(ReconciliationIssue("order_quantity_mismatch", "requested quantity differs", key=key))
        if right.executed_quantity < Decimal("0") or right.executed_quantity > right.quantity:
            issues.append(ReconciliationIssue("invalid_venue_fill", "venue executed quantity is invalid", key=key))
        if left.executed_quantity != right.executed_quantity:
            issues.append(ReconciliationIssue("order_fill_mismatch", "executed quantity differs", key=key))
        if right.status.lower() in {"unknown", "pending_unknown"}:
            issues.append(ReconciliationIssue("order_status_unknown", "venue status is unknown", key=key))
        elif left.status != right.status:
            issues.append(ReconciliationIssue("order_status_mismatch", "order status differs", key=key))
    unknown_codes = {
        "invalid_snapshot_key",
        "observation_time_unknown",
        "reconciliation_time_unknown",
        "order_status_unknown",
    }
    if any(issue.code.endswith("unknown") or issue.code in unknown_codes for issue in issues):
        state = ReconciliationState.UNKNOWN
    elif issues:
        state = ReconciliationState.UNRECONCILED
    else:
        state = ReconciliationState.RECONCILED
    return ReconciliationReport(state, observed_at, fresh, complete, tuple(issues), "orders")


def reconcile_balances(
    local: Iterable[BalanceSnapshot],
    venue: Iterable[BalanceSnapshot],
    *,
    as_of_ms: int | None,
    max_age_ms: int = 60_000,
    tolerance: Decimal = Decimal("0.00000001"),
) -> ReconciliationReport:
    """Compare balances by asset with an exact, explicit tolerance."""
    if not _valid_decimal(tolerance):
        raise ValueError("tolerance must be a non-negative finite Decimal")
    local, venue = tuple(local), tuple(venue)
    observed_at, fresh, issues = _freshness(local, venue, as_of_ms=as_of_ms, max_age_ms=max_age_ms)
    local_rows, local_issues = _index(local, "asset")
    venue_rows, venue_issues = _index(venue, "asset")
    issues.extend(local_issues)
    issues.extend(venue_issues)
    complete = True
    for key in sorted(set(local_rows) | set(venue_rows)):
        left = local_rows.get(key)
        right = venue_rows.get(key)
        if left is None or right is None:
            issues.append(ReconciliationIssue("balance_missing_side", "asset exists in only one snapshot", key=key))
            complete = False
            continue
        assert isinstance(left, BalanceSnapshot) and isinstance(right, BalanceSnapshot)
        if not all(_valid_decimal(value) for value in (right.wallet_balance, right.available_balance)):
            issues.append(ReconciliationIssue("invalid_venue_balance", "venue balance is invalid", key=key))
        if abs(left.wallet_balance - right.wallet_balance) > tolerance:
            issues.append(ReconciliationIssue("wallet_balance_mismatch", "wallet balance differs", key=key))
        if abs(left.available_balance - right.available_balance) > tolerance:
            issues.append(ReconciliationIssue("available_balance_mismatch", "available balance differs", key=key))
    unknown_codes = {"invalid_snapshot_key", "observation_time_unknown", "reconciliation_time_unknown"}
    state = ReconciliationState.UNKNOWN if any(issue.code.endswith("unknown") or issue.code in unknown_codes for issue in issues) else ReconciliationState.UNRECONCILED if issues else ReconciliationState.RECONCILED
    return ReconciliationReport(state, observed_at, fresh, complete, tuple(issues), "balances")


def reconcile_positions(
    local: Iterable[PositionSnapshot],
    venue: Iterable[PositionSnapshot],
    *,
    as_of_ms: int | None,
    max_age_ms: int = 60_000,
    tolerance: Decimal = Decimal("0.00000001"),
) -> ReconciliationReport:
    """Compare position quantity and entry price by ``symbol:side``."""
    if not _valid_decimal(tolerance):
        raise ValueError("tolerance must be a non-negative finite Decimal")
    local, venue = tuple(local), tuple(venue)
    observed_at, fresh, issues = _freshness(local, venue, as_of_ms=as_of_ms, max_age_ms=max_age_ms)
    local_rows, local_issues = _position_index(local)
    venue_rows, venue_issues = _position_index(venue)
    issues.extend(local_issues)
    issues.extend(venue_issues)
    complete = True
    for key in sorted(set(local_rows) | set(venue_rows)):
        left, right = local_rows.get(key), venue_rows.get(key)
        if left is None or right is None:
            issues.append(ReconciliationIssue("position_missing_side", "position exists in only one snapshot", key=key))
            complete = False
            continue
        assert isinstance(left, PositionSnapshot) and isinstance(right, PositionSnapshot)
        if not _valid_decimal(right.quantity) or right.quantity < Decimal("0"):
            issues.append(ReconciliationIssue("invalid_venue_position", "venue quantity is invalid", key=key))
        if abs(left.quantity - right.quantity) > tolerance:
            issues.append(ReconciliationIssue("position_quantity_mismatch", "position quantity differs", key=key))
        if left.entry_price is not None and right.entry_price is not None and abs(left.entry_price - right.entry_price) > tolerance:
            issues.append(ReconciliationIssue("position_entry_mismatch", "position entry price differs", key=key))
    unknown_codes = {"invalid_snapshot_key", "observation_time_unknown", "reconciliation_time_unknown"}
    state = ReconciliationState.UNKNOWN if any(issue.code.endswith("unknown") or issue.code in unknown_codes for issue in issues) else ReconciliationState.UNRECONCILED if issues else ReconciliationState.RECONCILED
    return ReconciliationReport(state, observed_at, fresh, complete, tuple(issues), "positions")


def _position_index(
    items: Iterable[PositionSnapshot],
) -> tuple[dict[str, PositionSnapshot], list[ReconciliationIssue]]:
    indexed: dict[str, PositionSnapshot] = {}
    issues: list[ReconciliationIssue] = []
    for row in items:
        if not isinstance(row.symbol, str) or not row.symbol or not isinstance(row.side, str) or not row.side:
            issues.append(ReconciliationIssue("invalid_snapshot_key", "position symbol and side are required"))
            continue
        key = f"{row.symbol}:{row.side}"
        if key in indexed:
            issues.append(ReconciliationIssue("duplicate_snapshot_key", f"duplicate position: {key}", key=key))
            continue
        indexed[key] = row
    return indexed, issues


def reconcile_account(
    *,
    local_orders: Iterable[OrderSnapshot],
    venue_orders: Iterable[OrderSnapshot],
    local_balances: Iterable[BalanceSnapshot],
    venue_balances: Iterable[BalanceSnapshot],
    local_positions: Iterable[PositionSnapshot],
    venue_positions: Iterable[PositionSnapshot],
    as_of_ms: int | None,
    max_age_ms: int = 60_000,
    tolerance: Decimal = Decimal("0.00000001"),
) -> ReconciliationReport:
    """Run all account comparisons and return one fail-closed report."""
    reports = (
        reconcile_orders(local_orders, venue_orders, as_of_ms=as_of_ms, max_age_ms=max_age_ms),
        reconcile_balances(
            local_balances,
            venue_balances,
            as_of_ms=as_of_ms,
            max_age_ms=max_age_ms,
            tolerance=tolerance,
        ),
        reconcile_positions(
            local_positions,
            venue_positions,
            as_of_ms=as_of_ms,
            max_age_ms=max_age_ms,
            tolerance=tolerance,
        ),
    )
    issues = tuple(issue for report in reports for issue in report.issues)
    observed_values = [report.observed_at_ms for report in reports if report.observed_at_ms is not None]
    observed_at = min(observed_values) if len(observed_values) == len(reports) else None
    fresh = all(report.fresh for report in reports)
    complete = all(report.complete for report in reports)
    if any(report.state is ReconciliationState.UNKNOWN for report in reports):
        state = ReconciliationState.UNKNOWN
    elif any(report.state is ReconciliationState.UNRECONCILED for report in reports):
        state = ReconciliationState.UNRECONCILED
    else:
        state = ReconciliationState.RECONCILED
    return ReconciliationReport(state, observed_at, fresh, complete, issues, "all")


__all__ = [
    "BalanceSnapshot",
    "IssueSeverity",
    "OrderSnapshot",
    "PositionSnapshot",
    "ReconciliationIssue",
    "ReconciliationReport",
    "ReconciliationState",
    "reconcile_balances",
    "reconcile_account",
    "reconcile_orders",
    "reconcile_positions",
]
