from decimal import Decimal

import pytest

from packages.domain import MIN_LISTING_AGE_MS, SymbolObservation
from packages.signals import calculate_cross_sectional_momentum, select_universe


AS_OF = 1_800_000_000_000


def make_observation(
    index: int,
    *,
    volume: int | None = None,
    momentum: int = 0,
    listed_at_ms: int | None = None,
    **flags: bool,
) -> SymbolObservation:
    return SymbolObservation(
        symbol=f"COIN{index:02d}USDT",
        as_of_ms=AS_OF,
        listed_at_ms=AS_OF - MIN_LISTING_AGE_MS if listed_at_ms is None else listed_at_ms,
        price=Decimal("10"),
        volume_24h_usdt=Decimal(str(volume if volume is not None else 1000 - index)),
        returns_by_timeframe={
            period: Decimal(str(momentum)) for period in ("15m", "1h", "4h", "1d")
        },
        vol_by_timeframe={period: Decimal("1") for period in ("15m", "1h", "4h", "1d")},
        quantity_step=Decimal("0.001"),
        min_quantity=Decimal("0.001"),
        min_notional=Decimal("1"),
        tick_size=Decimal("0.01"),
        **flags,
    )


def test_select_universe_filters_and_caps_by_quote_volume() -> None:
    observations = [make_observation(index) for index in range(60)]
    observations[0] = make_observation(0, tradable=False)
    observations[1] = make_observation(1, extreme_volatility=True)
    observations[2] = make_observation(2, listed_at_ms=AS_OF - MIN_LISTING_AGE_MS + 1)

    universe = select_universe(observations, AS_OF, equity=Decimal("1000"))

    assert len(universe) == 50
    assert all(item.tradable and not item.extreme_volatility for item in universe)
    assert universe[0].symbol == "COIN03USDT"
    assert universe[-1].volume_24h_usdt <= universe[-2].volume_24h_usdt


def test_momentum_uses_volatility_adjustment_and_returns_ten_each_side() -> None:
    observations = [make_observation(index, momentum=index - 12) for index in range(25)]

    signals = calculate_cross_sectional_momentum(observations, AS_OF, equity=Decimal("1000"))

    assert len(signals) == 25
    assert sum(signal.side == "long" for signal in signals) == 10
    assert sum(signal.side == "short" for signal in signals) == 10
    assert all(signal.score > 0 for signal in signals if signal.side == "long")
    assert all(signal.score < 0 for signal in signals if signal.side == "short")
    assert [signal.rank for signal in signals] == list(range(1, 26))


def test_missing_period_is_excluded_without_fabricating_a_score() -> None:
    observations = [make_observation(0, momentum=2), make_observation(1, momentum=-2)]
    incomplete = observations[1].model_copy(update={"returns_by_timeframe": {"15m": Decimal("1")}})

    signals = calculate_cross_sectional_momentum(
        [observations[0], incomplete], AS_OF, equity=Decimal("1000")
    )

    assert len(signals) == 1
    assert signals[0].symbol == observations[0].symbol


def test_timestamp_must_be_on_decision_grid() -> None:
    with pytest.raises(ValueError, match="15-minute boundary"):
        select_universe([make_observation(0)], AS_OF + 1, equity=Decimal("1000"))


def test_duplicate_symbol_at_same_decision_time_is_rejected() -> None:
    observation = make_observation(0)
    with pytest.raises(ValueError, match="duplicate observation"):
        select_universe([observation, observation], AS_OF, equity=Decimal("1000"))


@pytest.mark.parametrize(
    "update",
    [
        {"symbol": "ABCUSDC"},
        {"as_of_ms": AS_OF + 900_000},
        {"as_of_ms": AS_OF - 900_000},
        {"liquid": False},
        {"complete": False},
        {"volume_24h_usdt": Decimal(0)},
        {"min_quantity": Decimal("12.001")},
        {"quantity_step": Decimal(5), "min_notional": Decimal(101)},
        {"vol_by_timeframe": {key: Decimal(0) for key in ("15m", "1h", "4h", "1d")}},
    ],
)
def test_invalid_or_unexecutable_market_is_excluded(update) -> None:
    item = make_observation(1).model_copy(update=update)
    assert select_universe([item], AS_OF, equity=Decimal("1000")) == ()


def test_sub_tick_mark_is_preserved_in_universe_and_momentum() -> None:
    item = make_observation(1, momentum=1).model_copy(update={"price": Decimal("10.001")})
    observations = (item, make_observation(2, momentum=-1))
    universe = select_universe(observations, AS_OF, equity=Decimal("1000"))
    assert universe == observations
    assert universe[0].price == Decimal("10.001")
    signals = calculate_cross_sectional_momentum(observations, AS_OF, equity=Decimal("1000"))
    assert [(signal.symbol, signal.side) for signal in signals] == [
        ("COIN01USDT", "long"), ("COIN02USDT", "short")
    ]


def test_small_account_notional_at_exact_limit() -> None:
    item = make_observation(1).model_copy(update={"min_notional": Decimal("120")})
    assert select_universe([item], AS_OF, equity=Decimal("1000")) == (item,)
    assert select_universe([item], AS_OF, equity=Decimal("999.99")) == ()


def test_ties_are_deterministic_and_no_bias_generates_orders() -> None:
    items = [make_observation(index, volume=100, momentum=1) for index in range(22)]
    assert select_universe(reversed(items), AS_OF, equity=Decimal("1000")) == tuple(items)
    signals = calculate_cross_sectional_momentum(reversed(items), AS_OF, equity=Decimal("1000"))
    assert [s.symbol for s in signals] == [i.symbol for i in items]
    assert all(s.side == "flat" and s.score == Decimal(0) for s in signals)


def test_weighted_volatility_adjusted_returns_then_cross_sectional_z_score() -> None:
    # 各周期收益均为 1，波动率分别为 1、2、3、4，合成强度 0.4。
    item = make_observation(1, momentum=1)
    weighted = item.model_copy(
        update={
            "vol_by_timeframe": {
                "15m": Decimal(1),
                "1h": Decimal(2),
                "4h": Decimal(3),
                "1d": Decimal(4),
            }
        }
    )
    equal = make_observation(2)
    comparison = equal.model_copy(
        update={"returns_by_timeframe": {key: Decimal("0.4") for key in equal.returns_by_timeframe}}
    )
    low = make_observation(3, momentum=-1)
    signals = calculate_cross_sectional_momentum(
        [weighted, comparison, low], AS_OF, equity=Decimal("1000")
    )
    assert signals[0].score == signals[1].score
    assert [s.side for s in signals] == ["long", "long", "short"]
    assert abs(signals[-1].score + Decimal(2).sqrt()) < Decimal("1e-26")
    assert all(s.as_of_ms == AS_OF for s in signals)
