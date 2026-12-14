from decimal import Decimal as D

import pytest

from packages.domain import Signal
from packages.portfolio import allocate_targets

AS_OF = 1_800_000_000_000


def candidates(longs: int = 1, shorts: int = 1) -> list[Signal]:
    return [
        Signal(
            symbol=f"{side[0]}{i}USDT",
            as_of_ms=AS_OF,
            score=D(i + 1) * direction,
            side=side,
            rank=i + 1,
        )
        for side, direction, count in (("long", 1, longs), ("short", -1, shorts))
        for i in range(count)
    ]


def values(rows: list[Signal], value: str = "1") -> dict[str, D]:
    return {row.symbol: D(value) for row in rows}


@pytest.mark.parametrize(
    "longs, shorts, long_value, short_value",
    [(10, 10, 750, 750), (2, 3, 150, 225), (1, 0, 50, 0), (0, 10, 0, 500), (0, 0, 0, 0)],
)
def test_total_budgets_scale_with_opportunities(longs, shorts, long_value, short_value):
    rows = candidates(longs, shorts)
    result = allocate_targets(rows, values(rows), D("1000"), as_of_ms=AS_OF)
    assert result.as_of_ms == AS_OF
    assert result.long_notional == long_value
    assert result.short_notional == short_value
    assert result.gross_notional == long_value + short_value
    assert len(result.targets) == longs + shorts


def test_equal_risk_weights_obey_single_symbol_ceiling_and_leave_unused_budget_idle():
    rows = candidates(2, 1)
    vols = values(rows, "0.09")
    vols[rows[0].symbol] = D("0.01")
    result = allocate_targets(rows, values(rows), D("1000"), volatilities=vols)
    targets = {t.symbol: t for t in result.targets}
    assert targets[rows[0].symbol].notional == 120
    risks = [targets[s.symbol].notional * vols[s.symbol] for s in rows[:2]]
    assert abs(risks[0] - risks[1]) < D("1e-8")
    assert result.long_notional < 150
    assert result.short_notional == 75


def test_equal_volatility_does_not_lose_a_whole_lot_to_decimal_roundoff():
    rows = candidates(10, 0)
    result = allocate_targets(
        rows,
        values(rows),
        D("1000"),
        quantity_steps=values(rows),
        volatilities=values(rows, "0.06"),
    )
    assert result.long_notional == 500


def test_filtering_a_side_reapplies_one_sided_limits_and_exchange_steps():
    rows = candidates(2, 1)
    minima = values(rows)
    minima[rows[-1].symbol] = D("76")
    result = allocate_targets(
        rows,
        values(rows, "3"),
        D("1000"),
        quantity_steps=values(rows, "0.25"),
        min_notionals=minima,
    )
    assert len(result.targets) == 2
    assert all(t.quantity == D("16.50") and t.side == "long" for t in result.targets)
    assert result.gross_notional == D("99")


def test_rechecking_minimum_quantity_after_shrink_may_leave_no_executable_slots():
    rows = candidates()
    result = allocate_targets(
        rows,
        values(rows),
        D("1000"),
        min_quantities={rows[0].symbol: D("76"), rows[1].symbol: D("51")},
    )
    assert result.targets == ()


def test_duplicate_and_mixed_timestamp_signals_fail_closed():
    rows = candidates()
    with pytest.raises(ValueError, match="duplicate"):
        allocate_targets([*rows, rows[0]], values(rows), D("1000"))
    stale = rows[1].model_copy(update={"as_of_ms": AS_OF - 900000})
    with pytest.raises(ValueError, match="timestamps"):
        allocate_targets([rows[0], stale], values(rows), D("1000"))


@pytest.mark.parametrize("invalid", [D("-1"), D("NaN"), D("Infinity"), 0.1])
def test_invalid_money_must_not_reach_targets(invalid):
    rows = candidates()
    with pytest.raises(ValueError):
        allocate_targets(rows, values(rows), invalid)
    with pytest.raises(ValueError):
        allocate_targets(rows, {rows[0].symbol: invalid}, D("1000"))


def test_unpriced_symbol_or_loosened_account_policy_is_rejected():
    rows = candidates()
    with pytest.raises(ValueError, match="missing price"):
        allocate_targets(rows, {}, D("1000"))
    with pytest.raises(ValueError, match="policy"):
        allocate_targets(rows, values(rows), D("1000"), per_symbol_limit=D("0.13"))
    assert allocate_targets(rows, values(rows), D("0")).targets == ()


def test_only_top_ten_by_strength_are_considered_per_side():
    rows = candidates(11, 11)
    result = allocate_targets(rows, values(rows), D("1000"))
    assert len(result.targets) == 20
    assert {t.symbol for t in result.targets}.isdisjoint({"s0USDT", "l0USDT"})
    assert result == allocate_targets(reversed(rows), values(rows), D("1000"))


def test_flat_signals_need_no_price_and_contradictory_directions_are_rejected():
    row = candidates()[0]
    flat = row.model_copy(update={"score": D(0), "side": "flat"})
    assert allocate_targets([flat], {}, D("1000")).targets == ()
    with pytest.raises(ValueError, match="direction"):
        allocate_targets([row.model_copy(update={"score": D(-1)})], {}, D("1000"))


def test_tighter_gross_limit_reduces_both_sides():
    rows = candidates(10, 10)
    result = allocate_targets(rows, values(rows), D("1000"), gross_limit=D("0.8"))
    assert result.long_notional == result.short_notional == 400
