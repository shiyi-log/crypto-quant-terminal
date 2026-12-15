"""按决策时点选取可交易合约并计算多周期、波动率调整的横截面动量。"""

from collections.abc import Iterable
from decimal import Decimal, DecimalException, localcontext

from packages.domain import (
    INTERVAL_MS,
    MAX_SYMBOL_EXPOSURE,
    MIN_LISTING_AGE_MS,
    TIMEFRAME_WEIGHTS,
    Signal,
    SymbolObservation,
)

_UNIVERSE_LIMIT = 50
_SIDE_LIMIT = 10


def _is_executable(item: SymbolObservation, equity: Decimal) -> bool:
    # 此处只排除即使用满单币额度也无法下单的币种，实际分配金额仍需按步进复核。
    with localcontext() as context:
        context.prec = 50
        try:
            if item.price % item.tick_size:
                return False
            steps = (equity * MAX_SYMBOL_EXPOSURE) // (item.price * item.quantity_step)
            quantity = steps * item.quantity_step
            return quantity >= item.min_quantity and quantity * item.price >= item.min_notional
        except DecimalException:
            return False


def _eligible(item: SymbolObservation, as_of_ms: int, equity: Decimal) -> bool:
    return (
        item.symbol.endswith("USDT")
        and item.tradable
        and item.liquid
        and item.complete
        and not item.extreme_volatility
        and as_of_ms - item.listed_at_ms >= MIN_LISTING_AGE_MS
        and item.volume_24h_usdt > 0
        and all(
            period in item.returns_by_timeframe
            and item.returns_by_timeframe[period].is_finite()
            and period in item.vol_by_timeframe
            and item.vol_by_timeframe[period].is_finite()
            and item.vol_by_timeframe[period] > 0
            for period in TIMEFRAME_WEIGHTS
        )
        and _is_executable(item, equity)
    )


def select_universe(
    observations: Iterable[SymbolObservation],
    as_of_ms: int,
    *,
    equity: Decimal,
) -> tuple[SymbolObservation, ...]:
    """先过滤当前决策截面，再按 24 小时成交额降序取前 50，平局按合约名排序。"""
    if type(as_of_ms) is not int or as_of_ms < 0 or as_of_ms % INTERVAL_MS["15m"]:
        raise ValueError("as_of_ms must be a UTC 15-minute boundary in milliseconds")
    if not isinstance(equity, Decimal) or not equity.is_finite():
        raise ValueError("equity must be a finite Decimal")
    if equity <= 0:
        return ()
    eligible = []
    seen = set()
    for item in observations:
        if item.as_of_ms != as_of_ms:
            continue
        if item.symbol in seen:
            raise ValueError(f"duplicate observation for {item.symbol} at {as_of_ms}")
        seen.add(item.symbol)
        if _eligible(item, as_of_ms, equity):
            eligible.append(item)
    eligible.sort(key=lambda item: (item.volume_24h_usdt.copy_negate(), item.symbol))
    return tuple(eligible[:_UNIVERSE_LIMIT])


def _adjusted_momentum(item: SymbolObservation) -> Decimal:
    return sum(
        (
            weight * item.returns_by_timeframe[period] / item.vol_by_timeframe[period]
            for period, weight in TIMEFRAME_WEIGHTS.items()
        ),
        Decimal(0),
    )


def calculate_cross_sectional_momentum(
    observations: Iterable[SymbolObservation],
    as_of_ms: int,
    *,
    equity: Decimal,
) -> tuple[Signal, ...]:
    """合成波动率调整收益后执行横截面标准化，返回包含空仓项的完整强弱排名。"""
    universe = select_universe(observations, as_of_ms, equity=equity)
    count = len(universe)
    if not count:
        return ()
    with localcontext() as context:
        context.prec = 50
        adjusted = {item.symbol: _adjusted_momentum(item) for item in universe}
        ranked = sorted(adjusted, key=lambda symbol: (adjusted[symbol].copy_negate(), symbol))
        mean = sum(adjusted.values()) / count
        # 同值截面不能通过舍入误差产生信号。
        if adjusted[ranked[0]] == adjusted[ranked[-1]]:
            deviation = Decimal(0)
        else:
            variance = sum((value - mean) ** 2 for value in adjusted.values()) / count
            deviation = variance.sqrt()
        signals = []
        for rank, symbol in enumerate(ranked, start=1):
            score = (adjusted[symbol] - mean) / deviation if deviation else Decimal(0)
            if rank <= _SIDE_LIMIT and score > 0:
                side = "long"
            elif rank > count - _SIDE_LIMIT and score < 0:
                side = "short"
            else:
                side = "flat"
            signals.append(
                Signal(symbol=symbol, as_of_ms=as_of_ms, score=score, side=side, rank=rank)
            )
        return tuple(signals)


__all__ = ["calculate_cross_sectional_momentum", "select_universe"]
