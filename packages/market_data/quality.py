"""Freshness and candle continuity checks for exchange observations."""
from __future__ import annotations

from collections import Counter

from .models import Candle, INTERVAL_MS, QualityReport


def assess_observation(
    observed_at_ms: int | None,
    *,
    now_ms: int | None,
    max_age_ms: int | None,
) -> QualityReport:
    """Assess a timestamped observation using an explicit freshness budget."""
    if observed_at_ms is None or now_ms is None or max_age_ms is None:
        return QualityReport("unknown", observed_at_ms, None, reasons=("freshness_budget_missing",))
    if observed_at_ms < 0 or now_ms < 0 or max_age_ms < 0:
        return QualityReport("invalid", observed_at_ms, None, reasons=("negative_timestamp_or_budget",))
    age_ms = now_ms - observed_at_ms
    if age_ms < 0:
        return QualityReport("invalid", observed_at_ms, age_ms, reasons=("observation_from_future",))
    if age_ms > max_age_ms:
        return QualityReport("stale", observed_at_ms, age_ms, reasons=("freshness_budget_exceeded",))
    return QualityReport("fresh", observed_at_ms, age_ms)


def assess_candles(
    candles: tuple[Candle, ...] | list[Candle],
    *,
    now_ms: int | None,
    max_age_ms: int | None,
) -> QualityReport:
    """Check a candle series, using only exchange-closed bars for continuity."""
    if not candles:
        return QualityReport("missing", None, None, reasons=("no_candles",))
    interval = candles[0].interval
    interval_ms = INTERVAL_MS[interval]
    if now_ms is None or max_age_ms is None:
        return QualityReport(
            "unknown", None, None, interval_ms, reasons=("freshness_budget_missing",)
        )

    reasons: list[str] = []
    for candle in candles:
        if candle.interval != interval:
            reasons.append("mixed_intervals")
        if candle.open_time_ms < 0 or candle.close_time_ms < candle.open_time_ms:
            reasons.append("invalid_candle_timestamp")
        if candle.open_time_ms % interval_ms != 0:
            reasons.append("unaligned_candle_open")
        if candle.open_time_ms > now_ms:
            reasons.append("future_candle")
        if candle.high < max(candle.open, candle.close, candle.low):
            reasons.append("invalid_ohlc_high")
        if candle.low > min(candle.open, candle.close, candle.high):
            reasons.append("invalid_ohlc_low")
        if candle.is_closed != (candle.close_time_ms < now_ms):
            reasons.append("closed_flag_mismatch")
    if reasons:
        return QualityReport("invalid", None, None, interval_ms, reasons=tuple(sorted(set(reasons))))

    closed = sorted((c for c in candles if c.is_closed), key=lambda c: c.open_time_ms)
    if not closed:
        return QualityReport(
            "incomplete", None, None, interval_ms, partial_latest=True,
            reasons=("no_exchange_closed_candles",),
        )
    duplicate_count = sum(count - 1 for count in Counter(c.open_time_ms for c in closed).values() if count > 1)
    if duplicate_count:
        return QualityReport(
            "invalid", closed[-1].close_time_ms, now_ms - closed[-1].close_time_ms,
            interval_ms, len(closed), reasons=("duplicate_candle_open",),
        )

    missing_intervals = 0
    for previous, current in zip(closed, closed[1:]):
        gap = current.open_time_ms - previous.open_time_ms
        if gap <= 0 or gap % interval_ms:
            return QualityReport(
                "invalid", closed[-1].close_time_ms, now_ms - closed[-1].close_time_ms,
                interval_ms, len(closed), reasons=("invalid_candle_spacing",),
            )
        missing_intervals += gap // interval_ms - 1
    last = closed[-1]
    age_ms = now_ms - last.close_time_ms
    partial_latest = any(not candle.is_closed for candle in candles)
    if missing_intervals:
        return QualityReport(
            "gapped", last.close_time_ms, age_ms, interval_ms, len(closed),
            missing_intervals, partial_latest, ("candle_gap",),
        )
    if age_ms < 0:
        return QualityReport(
            "invalid", last.close_time_ms, age_ms, interval_ms, len(closed),
            partial_latest=partial_latest, reasons=("closed_candle_from_future",),
        )
    if age_ms > max_age_ms:
        return QualityReport(
            "stale", last.close_time_ms, age_ms, interval_ms, len(closed),
            partial_latest=partial_latest, reasons=("freshness_budget_exceeded",),
        )
    return QualityReport(
        "fresh", last.close_time_ms, age_ms, interval_ms, len(closed),
        partial_latest=partial_latest,
    )
