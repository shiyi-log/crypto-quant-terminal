from decimal import Decimal

from packages.market_data.models import Candle
from packages.market_data.quality import assess_candles, assess_observation


def candle(open_time, close_time, now, *, is_closed=None):
    return Candle(
        "BTCUSDT", "15m", open_time, close_time,
        Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"),
        Decimal("1"), Decimal("100"), 10,
        close_time < now if is_closed is None else is_closed,
    )


def test_quality_distinguishes_missing_incomplete_stale_gap_and_fresh():
    now = 1_800_000_900_001
    interval = 15 * 60_000
    assert assess_candles([], now_ms=now, max_age_ms=interval * 2).state == "missing"
    assert assess_candles(
        [candle(1_800_000_000_000, 1_800_000_899_999, 1_800_000_000_001)],
        now_ms=1_800_000_000_001, max_age_ms=interval * 2,
    ).state == "incomplete"
    assert assess_candles(
        [candle(1_799_999_100_000, 1_799_999_999_999, now)],
        now_ms=now, max_age_ms=1,
    ).state == "stale"
    gap = assess_candles(
        [candle(1_799_998_200_000, 1_799_999_099_999, now),
         candle(1_800_000_000_000, 1_800_000_899_999, now)],
        now_ms=now, max_age_ms=interval * 2,
    )
    assert gap.state == "gapped" and gap.missing_intervals == 1
    fresh = assess_candles(
        [candle(1_800_000_000_000, 1_800_000_899_999, now)],
        now_ms=now, max_age_ms=interval * 2,
    )
    assert fresh.state == "fresh"


def test_quality_flags_invalid_spacing_alignment_and_future_observations():
    now = 1_800_000_900_001
    report = assess_candles(
        [candle(1_800_000_000_001, 1_800_000_899_999, now)],
        now_ms=now, max_age_ms=1_800_000,
    )
    assert report.state == "invalid"
    assert "unaligned_candle_open" in report.reasons
    assert assess_observation(
        now + 1, now_ms=now, max_age_ms=100,
    ).state == "invalid"
    assert assess_observation(
        now - 101, now_ms=now, max_age_ms=100,
    ).state == "stale"
    assert assess_observation(
        now, now_ms=None, max_age_ms=100,
    ).state == "unknown"
