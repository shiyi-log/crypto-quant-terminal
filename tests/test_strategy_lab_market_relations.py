"""Market relationships are reconstructed from observed, closed hourly candles."""

from itertools import cycle

import pytest

from strategy_lab_market_relations import read_market_relations


HOUR = 3_600_000
WINDOW_END = 1_800_000_000_000
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
TRX = "TRX/USDT:USDT"


def candles(changes, bars=169):
    price = 100.0
    rows = []
    for index, change in zip(range(bars), cycle(changes), strict=False):
        open_price = price
        price *= 1 + change
        rows.append(
            {
                "timestamp": WINDOW_END - (169 - index) * HOUR,
                "open": open_price,
                "high": max(open_price, price),
                "low": min(open_price, price),
                "close": price,
                "volume": 1.0,
                "extras": {"closed": True},
            }
        )
    return rows


class CandleArchive:
    def __init__(self, series):
        self.series = series
        self.ranges = []

    def get_candles(self, exchange, market, pair, timeframe, candle_type, *, limit, start, end):
        assert (exchange, market, timeframe, candle_type) == ("binance", "futures", "1h", "futures")
        self.ranges.append((pair, limit, start, end))
        bounded = [row for row in self.series[pair] if start <= row["timestamp"] <= end]
        return bounded[-limit:]


def test_uses_signed_hourly_returns_and_stops_at_the_original_signal_close():
    archive = CandleArchive(
        {
            BTC: candles([0.02, -0.01], bars=174),
            ETH: candles([0.04, -0.02], bars=174),
            TRX: candles([-0.01, 0.005], bars=174),
        }
    )
    result = read_market_relations(
        archive,
        candle_ms=WINDOW_END - HOUR,
        observed_at_ms=WINDOW_END + 5 * HOUR,
        timeframe="1h",
    )

    assert archive.ranges == [
        (pair, 169, WINDOW_END - 169 * HOUR, WINDOW_END - HOUR) for pair in (BTC, ETH, TRX)
    ]
    assert result["window_start_ms"] == WINDOW_END - 168 * HOUR
    assert result["window_end_ms"] == WINDOW_END
    assert result["source"] == "binance_usdt_perpetual"
    assert result["method"] == "pearson_hourly_returns"
    assert result["time_basis"] == "historical_reconstructed"
    assert result["timeframe"] == "1h"
    assert result["status"] == "ready"
    assert result["nodes"] == [{"pair": BTC}, {"pair": ETH}, {"pair": TRX}]
    assert result["edges"] == [
        {
            "from": BTC,
            "to": ETH,
            "correlation": pytest.approx(1.0),
            "sample_count": 168,
            "reason_code": None,
        },
        {
            "from": BTC,
            "to": TRX,
            "correlation": pytest.approx(-1.0),
            "sample_count": 168,
            "reason_code": None,
        },
        {
            "from": ETH,
            "to": TRX,
            "correlation": pytest.approx(-1.0),
            "sample_count": 168,
            "reason_code": None,
        },
    ]


def test_pairs_only_adjacent_closes_available_by_the_observed_time():
    observed = WINDOW_END + 300_000
    btc = candles([0.02, -0.01])
    del btc[5]
    eth = candles([0.04, -0.02])
    eth[10]["extras"]["received_timestamp"] = observed + 1
    eth[15]["extras"]["live_event_timestamp"] = observed + 1
    eth[20]["extras"]["closed"] = False
    eth[25]["extras"]["live_snapshot_timestamp"] = observed + 1
    eth[30]["extras"]["received_timestamp"] = "unknown"
    eth[-1]["extras"]["live_event_timestamp"] = WINDOW_END + 1
    eth[-1]["extras"]["received_timestamp"] = observed
    archive = CandleArchive({BTC: btc, ETH: eth, TRX: candles([-0.01, 0.005])})
    result = read_market_relations(
        archive,
        candle_ms=WINDOW_END - HOUR,
        observed_at_ms=observed,
        timeframe="4h",
    )

    assert result["window_end_ms"] == WINDOW_END
    assert result["edges"][0] == {
        "from": BTC,
        "to": ETH,
        "correlation": pytest.approx(1.0),
        "sample_count": 156,
        "reason_code": None,
    }
    assert result["edges"][1]["sample_count"] == 166
    assert result["edges"][2]["sample_count"] == 158


def test_explains_short_coverage_and_zero_variance_without_synthetic_edges():
    archive = CandleArchive(
        {
            BTC: candles([0.02, -0.01]),
            ETH: candles([0.04, -0.02], bars=120),
            TRX: candles([0.0]),
        }
    )
    result = read_market_relations(
        archive,
        candle_ms=WINDOW_END - HOUR,
        observed_at_ms=WINDOW_END,
        timeframe="1h",
    )

    assert result["status"] == "insufficient"
    assert result["minimum_samples"] == 120
    assert result["edges"] == [
        {
            "from": BTC,
            "to": ETH,
            "correlation": None,
            "sample_count": 119,
            "reason_code": "insufficient_samples",
        },
        {
            "from": BTC,
            "to": TRX,
            "correlation": None,
            "sample_count": 168,
            "reason_code": "zero_variance",
        },
        {
            "from": ETH,
            "to": TRX,
            "correlation": None,
            "sample_count": 119,
            "reason_code": "insufficient_samples",
        },
    ]


def test_ready_at_the_minimum_paired_sample_count():
    archive = CandleArchive(
        {
            BTC: candles([0.02, -0.01], bars=121),
            ETH: candles([0.04, -0.02], bars=121),
            TRX: [],
        }
    )
    result = read_market_relations(
        archive,
        candle_ms=WINDOW_END - HOUR,
        observed_at_ms=WINDOW_END,
        timeframe="1h",
    )

    assert result["status"] == "ready"
    assert result["edges"][0]["sample_count"] == 120
    assert result["edges"][0]["correlation"] == pytest.approx(1.0)
    assert result["edges"][1]["sample_count"] == 0
