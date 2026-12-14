"""Historical market context for a recorded paper decision.

The current archive can reconstruct relationships using candles that had
closed by the decision. It does not retain every historical candle revision.
"""

from __future__ import annotations

from itertools import combinations
from math import isfinite
from statistics import StatisticsError, correlation
from typing import TYPE_CHECKING, Any

from storage_values import timestamp
from strategy_data import BTC, ETH, closed_candles, timeframe_milliseconds

if TYPE_CHECKING:
    from data_store import DataStore

TIMEFRAME = "1h"
HOUR_MS = timeframe_milliseconds(TIMEFRAME)
WINDOW_HOURS = 7 * 24
MINIMUM_SAMPLES = 120
PAIRS = (BTC, ETH, "TRX/USDT:USDT")
AVAILABILITY_FIELDS = (
    "received_timestamp",
    "exchange_event_timestamp",
    "live_event_timestamp",
    "live_snapshot_timestamp",
)


def _available_by(extras: dict[str, Any], observed_at_ms: int) -> bool:
    try:
        return all(
            timestamp(extras[name]) <= observed_at_ms
            for name in AVAILABILITY_FIELDS
            if extras.get(name) is not None
        )
    except (TypeError, ValueError, OverflowError):
        return False


def _hourly_returns(
    store: DataStore,
    pair: str,
    window_start: int,
    window_end: int,
    observed_at_ms: int,
) -> dict[int, float]:
    # The first close precedes the return window by one interval. Storage keys
    # candles by open time. Both query bounds below are inclusive.
    first_open = max(0, window_start - HOUR_MS)
    last_open = window_end - HOUR_MS
    if last_open < first_open:
        return {}
    rows = store.get_candles(
        "binance",
        "futures",
        pair,
        TIMEFRAME,
        "futures",
        limit=WINDOW_HOURS + 1,
        start=first_open,
        end=last_open,
    )
    closes = {
        row["timestamp"] + HOUR_MS: row["close"]
        for row in closed_candles(rows, TIMEFRAME)
        if first_open <= row["timestamp"] <= last_open
        and _available_by(row["extras"], observed_at_ms)
    }
    returns = {}
    for time, close in closes.items():
        previous = closes.get(time - HOUR_MS)
        if previous is not None:
            # Close-to-close arithmetic returns, without spanning a missing hour.
            change = close / previous - 1.0
            if isfinite(change):
                returns[time] = change
    return returns


def _pearson(left: list[float], right: list[float]) -> float | None:
    # Pearson is invariant under positive scaling. Keep intermediate sums
    # finite even if a positive price in the archived input is very small.
    left_scale = max(map(abs, left))
    right_scale = max(map(abs, right))
    if not left_scale or not right_scale:
        return None
    try:
        coefficient = correlation(
            [value / left_scale for value in left],
            [value / right_scale for value in right],
        )
    except StatisticsError:
        return None
    return max(-1.0, min(1.0, coefficient))


def _edge(
    start: str,
    end: str,
    first: dict[int, float],
    second: dict[int, float],
) -> dict[str, Any]:
    shared = sorted(first.keys() & second.keys())
    coefficient = None
    reason = "insufficient_samples"
    if len(shared) >= MINIMUM_SAMPLES:
        coefficient = _pearson([first[hour] for hour in shared], [second[hour] for hour in shared])
        reason = "zero_variance" if coefficient is None else None
    return {
        "from": start,
        "to": end,
        "correlation": coefficient,
        "sample_count": len(shared),
        "reason_code": reason,
    }


def read_market_relations(
    store: DataStore,
    *,
    candle_ms: int,
    observed_at_ms: int,
    timeframe: str,
) -> dict[str, Any]:
    """Calculate bounded pairwise market relationships for one decision."""
    cutoff = min(candle_ms + timeframe_milliseconds(timeframe), observed_at_ms)
    window_end = cutoff // HOUR_MS * HOUR_MS
    window_start = window_end - WINDOW_HOURS * HOUR_MS
    series = {
        pair: _hourly_returns(store, pair, window_start, window_end, observed_at_ms)
        for pair in PAIRS
    }
    edges = [
        _edge(first, second, series[first], series[second])
        for first, second in combinations(PAIRS, 2)
    ]
    return {
        "status": "ready"
        if any(edge["correlation"] is not None for edge in edges)
        else "insufficient",
        "method": "pearson_hourly_returns",
        "source": "binance_usdt_perpetual",
        "time_basis": "historical_reconstructed",
        "timeframe": TIMEFRAME,
        "window_start_ms": window_start,
        "window_end_ms": window_end,
        "minimum_samples": MINIMUM_SAMPLES,
        "nodes": [{"pair": pair} for pair in PAIRS],
        "edges": edges,
    }
