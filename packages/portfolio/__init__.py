"""Allocate point-in-time USDⓈ-M targets, independent of venue and storage."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from fractions import Fraction

from packages.domain import (
    MAX_GROSS_EXPOSURE,
    MAX_ONE_SIDED_EXPOSURE,
    MAX_SIDE_EXPOSURE,
    MAX_SYMBOL_EXPOSURE,
    Portfolio,
    Signal,
    Target,
)

SLOTS_PER_SIDE = 10
_ONE = Decimal(1)
_ZERO = Decimal(0)
_DEFAULT_STEP = Decimal("0.00000001")


def _check(value: Decimal, name: str, *, allow_zero: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if value < 0 or (not allow_zero and value == 0):
        raise ValueError(f"invalid {name}")
    return value


def _parameter(
    mapping: Mapping[str, Decimal] | None,
    symbol: str,
    name: str,
    default: Decimal,
) -> Decimal:
    if mapping is None:
        return default
    if symbol not in mapping:
        raise ValueError(f"missing {name} for {symbol}")
    return _check(mapping[symbol], name, allow_zero=default == 0)


def allocate_targets(
    signals: Iterable[Signal],
    prices: Mapping[str, Decimal],
    equity: Decimal,
    *,
    quantity_steps: Mapping[str, Decimal] | None = None,
    min_quantities: Mapping[str, Decimal] | None = None,
    min_notionals: Mapping[str, Decimal] | None = None,
    volatilities: Mapping[str, Decimal] | None = None,
    gross_limit: Decimal = MAX_GROSS_EXPOSURE,
    side_limit: Decimal = MAX_SIDE_EXPOSURE,
    one_sided_limit: Decimal = MAX_ONE_SIDED_EXPOSURE,
    per_symbol_limit: Decimal = MAX_SYMBOL_EXPOSURE,
    as_of_ms: int | None = None,
) -> Portfolio:
    """Use inverse volatility within each side, equal notional if none is supplied.

    A missing slot leaves one tenth of that side's budget unused. Exchange
    minima can remove slots and even the entire other side, so repeat sizing
    until all survivors can trade. No pass can increase a surviving position.
    """
    _check(equity, "equity", allow_zero=True)
    for limit, maximum in (
        (gross_limit, MAX_GROSS_EXPOSURE),
        (side_limit, MAX_SIDE_EXPOSURE),
        (one_sided_limit, MAX_ONE_SIDED_EXPOSURE),
        (per_symbol_limit, MAX_SYMBOL_EXPOSURE),
    ):
        if _check(limit, "limit", allow_zero=True) > maximum:
            raise ValueError("an exposure limit cannot exceed the account policy")

    seen = set()
    groups = {"long": [], "short": []}
    for signal in signals:
        if as_of_ms is None:
            as_of_ms = signal.as_of_ms
        if signal.as_of_ms != as_of_ms:
            raise ValueError("mixed signal timestamps")
        if signal.symbol in seen:
            raise ValueError(f"duplicate signal for {signal.symbol}")
        seen.add(signal.symbol)
        if signal.side == "flat":
            continue
        if signal.score == 0 or (signal.score > 0) != (signal.side == "long"):
            raise ValueError("signal direction disagrees with score")
        groups[signal.side].append(signal)

    groups = {
        side: sorted(rows, key=lambda s: (-abs(s.score), s.symbol))[:SLOTS_PER_SIDE]
        for side, rows in groups.items()
        if rows
    }
    # 风险权重和手数在取整前保持精确比例，避免 1 / 0.06 舍入后少下一整手。
    weights = {
        s.symbol: 1 / Fraction(_parameter(volatilities, s.symbol, "volatility", _ONE))
        for rows in groups.values()
        for s in rows
    }
    risk_caps: dict[str, Fraction] = {}
    targets: list[Target] = []
    while groups:
        targets = []
        budget = min(gross_limit / len(groups), side_limit)
        if len(groups) == 1:
            budget = min(budget, one_sided_limit)
        for side, rows in groups.items():
            side_weights = [weights[s.symbol] for s in rows]
            side_budget = equity * budget * len(rows) / SLOTS_PER_SIDE
            # 同侧名义价值与波动率乘积相等，触及单币上限时同步缩小。
            risk = min(
                Fraction(side_budget) / sum(side_weights),
                Fraction(equity * per_symbol_limit) / max(side_weights),
            )
            risk_caps[side] = min(risk_caps.get(side, risk), risk)
            for signal in rows:
                symbol = signal.symbol
                if prices is None or symbol not in prices:
                    raise ValueError(f"missing price for {symbol}")
                price = _check(prices[symbol], "price")
                step = _parameter(quantity_steps, symbol, "quantity step", _DEFAULT_STEP)
                minimum = _parameter(min_quantities, symbol, "minimum quantity", _ZERO)
                min_value = _parameter(min_notionals, symbol, "minimum notional", _ZERO)
                lots = weights[symbol] * risk_caps[side] // Fraction(price * step)
                quantity = lots * step
                if quantity > 0 and quantity >= minimum and quantity * price >= min_value:
                    targets.append(Target(symbol=symbol, side=side, quantity=quantity, price=price))

        if len(targets) == sum(map(len, groups.values())):
            break
        survivors = {t.symbol for t in targets}
        groups = {
            side: kept
            for side, rows in groups.items()
            if (kept := [s for s in rows if s.symbol in survivors])
        }
    return Portfolio(targets=tuple(targets), equity=equity, as_of_ms=as_of_ms)
