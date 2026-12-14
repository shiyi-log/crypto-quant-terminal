from decimal import Decimal

import pytest

from packages.signals.features import rolling_features


AS_OF = 1_800_000_000_000
STEP = 15 * 60 * 1000


def series(count=1921):
    return {AS_OF - (count - 1 - index) * STEP: Decimal(100 + index) for index in range(count)}


def test_rolling_features_returns_all_timeframes_and_decimal_values():
    returns, volatilities = rolling_features(series(), AS_OF)
    assert set(returns) == {"15m", "1h", "4h", "1d"}
    assert returns["15m"] == Decimal("0.0004952947003467062902426944031698860822189202576")
    assert all(isinstance(value, Decimal) and value >= 0 for value in volatilities.values())


def test_rolling_features_rejects_gap_and_insufficient_history():
    points = series()
    del points[AS_OF - 5 * STEP]
    with pytest.raises(ValueError, match="gap"):
        rolling_features(points, AS_OF)
    with pytest.raises(ValueError, match="insufficient"):
        rolling_features(series(1920), AS_OF)
