"""Pure feature extraction from a contiguous 15 minute close series."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, localcontext

from packages.domain import INTERVAL_MS

_HORIZONS = {"15m": 1, "1h": 4, "4h": 16, "1d": 96}
_VOLATILITY_LOOKBACK = 20


def _std(values: list[Decimal]) -> Decimal:
    if len(values) < 2:
        return Decimal("0")
    mean = sum(values, Decimal("0")) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return variance.sqrt()


def rolling_features(
    closes: Mapping[int, Decimal],
    as_of_ms: int,
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Return latest multi-period returns and rolling 15m volatility.

    ``closes`` must contain a contiguous UTC 15 minute grid through
    ``as_of_ms``. Each return is the close-to-close change over its timeframe.
    Volatility is the sample standard deviation of the trailing 20 returns at
    the same timeframe. Missing history is rejected instead of being filled or
    inferred.
    """
    if type(as_of_ms) is not int or as_of_ms < 0 or as_of_ms % INTERVAL_MS["15m"]:
        raise ValueError("as_of_ms must be a UTC 15-minute boundary in milliseconds")
    if not closes or as_of_ms not in closes:
        raise ValueError("close series must include as_of_ms")
    if any(not isinstance(key, int) or key % INTERVAL_MS["15m"] for key in closes):
        raise ValueError("close timestamps must be UTC 15-minute boundaries")
    points = sorted(closes.items())
    for (previous_time, _), (current, value) in zip(points, points[1:]):
        if current - previous_time != INTERVAL_MS["15m"]:
            raise ValueError("close series contains a gap or duplicate timestamp")
    if any(
        not isinstance(value, Decimal) or not value.is_finite() or value <= 0 for _, value in points
    ):
        raise ValueError("close values must be positive finite Decimal values")
    if points[-1][0] != as_of_ms:
        raise ValueError("latest close must equal as_of_ms")
    values = [value for _, value in points]
    with localcontext() as context:
        context.prec = 50
        one = Decimal("1")
        returns: dict[str, Decimal] = {}
        volatilities: dict[str, Decimal] = {}
        for timeframe, horizon in _HORIZONS.items():
            required_closes = _VOLATILITY_LOOKBACK * horizon + 1
            if len(values) < required_closes:
                raise ValueError(f"insufficient history for {timeframe}")
            period_returns = []
            for offset in range(_VOLATILITY_LOOKBACK):
                end_index = len(values) - 1 - offset * horizon
                start_index = end_index - horizon
                period_returns.append(values[end_index] / values[start_index] - one)
            returns[timeframe] = period_returns[0]
            volatilities[timeframe] = _std(period_returns)
    return returns, volatilities


__all__ = ["rolling_features"]
