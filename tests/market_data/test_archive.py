from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import sqlite3

import pytest

from packages.market_data.archive import MarketArchive
from packages.market_data.models import Candle, FundingRate


FIRST = Candle(
    "BTCUSDT",
    "15m",
    0,
    899_999,
    Decimal("1.00000000000000000000001"),
    Decimal("2"),
    Decimal("1"),
    Decimal("1.75"),
    Decimal("123.456700"),
    Decimal("210.000000000000000004"),
    30,
    True,
)
SECOND = replace(FIRST, open_time_ms=900_000, close_time_ms=1_799_999)
RATE = FundingRate("BTCUSDT", 1_000, Decimal("-0.000000000000000001"), None, 12_345)


def test_candle_windows_preserve_precision_and_separate_series(tmp_path):
    path = tmp_path / "new" / "history.sqlite3"
    mark = replace(
        FIRST, kind="mark", base_volume=Decimal("0"), quote_volume=None, trade_count=None
    )
    hour = replace(FIRST, interval="1h", close_time_ms=3_599_999)
    eth = replace(FIRST, symbol="ETHUSDT")
    with MarketArchive(path) as store:
        assert store.insert_candles([SECOND, FIRST, mark, eth, hour, FIRST]) == 5
        assert store.insert_candles([replace(FIRST, close=Decimal("1.7500"))]) == 0
    with MarketArchive(path) as store:
        rows = store.load_candles("BTCUSDT", "15m", "trade", 0, 1_800_000)
        assert rows == (FIRST, SECOND)
        assert str(rows[0].base_volume) == "123.456700"
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 900_000) == (FIRST,)
        assert store.load_candles("BTCUSDT", "15m", "trade", 900_000, 1_800_000) == (SECOND,)
        assert store.load_candles("BTCUSDT", "15m", "mark", 0, 1_800_000) == (mark,)


def test_conflicting_candle_rolls_back_all_new_rows(tmp_path):
    with MarketArchive(tmp_path / "history.db") as store:
        store.insert_candles([FIRST])
        with pytest.raises(ValueError, match="conflict"):
            store.insert_candles([SECOND, replace(FIRST, trade_count=31)])
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 1_800_000) == (FIRST,)


@pytest.mark.parametrize(
    "invalid",
    [
        replace(SECOND, is_closed=False),
        replace(SECOND, open_time_ms=900_001, close_time_ms=1_800_000),
        replace(SECOND, close_time_ms=1_799_998),
        replace(SECOND, high=Decimal("1.5")),
        replace(SECOND, base_volume=Decimal("NaN")),
        replace(SECOND, quote_volume=Decimal("-1")),
        replace(SECOND, trade_count=-1),
        replace(SECOND, quote_volume=None),
        replace(SECOND, trade_count=None),
        replace(SECOND, kind="mark"),
    ],
)
def test_invalid_candle_rejects_whole_batch(tmp_path, invalid):
    with MarketArchive(tmp_path / "history.db") as store:
        with pytest.raises(ValueError):
            store.insert_candles([FIRST, invalid])
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 1_800_000) == ()


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE candles SET close_time_ms=open_time_ms",
        "UPDATE candles SET base_volume='-1'",
        "UPDATE candles SET high='broken'",
        "UPDATE candles SET quote_volume='NaN'",
    ],
)
def test_candle_window_rejects_corrupt_history(tmp_path, damage):
    path = tmp_path / "history.db"
    with MarketArchive(path) as store:
        store.insert_candles([FIRST])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(damage)
    with MarketArchive(path) as store, pytest.raises(ValueError):
        store.load_candles("BTCUSDT", "15m", "trade", 0, 900_000)


def test_funding_preserves_first_fetch_and_uses_half_open_windows(tmp_path):
    second = replace(RATE, funding_time_ms=2_003, mark_price=Decimal("3.141592653589793238"))
    with MarketArchive(tmp_path / "history.db") as store:
        assert store.insert_funding([second, RATE, replace(RATE, symbol="ETHUSDT")]) == 3
        assert store.insert_funding([replace(RATE, fetched_at_ms=16_000)]) == 0
        assert store.load_funding("BTCUSDT", 1_000, 2_004) == (RATE, second)
        assert store.load_funding("BTCUSDT", 1_000, 2_003) == (RATE,)
        assert store.load_funding("BTCUSDT", 1_001, 2_004) == (second,)


@pytest.mark.parametrize(
    "changed",
    [
        replace(RATE, rate=Decimal("0")),
        replace(RATE, mark_price=Decimal("3")),
    ],
)
def test_funding_conflict_in_same_batch_rolls_back(tmp_path, changed):
    with MarketArchive(tmp_path / "history.db") as store:
        with pytest.raises(ValueError, match="conflict"):
            store.insert_funding([RATE, changed])
        assert store.load_funding("BTCUSDT", 0, 10_000) == ()


@pytest.mark.parametrize(
    "invalid",
    [
        replace(RATE, rate=Decimal("Infinity")),
        replace(RATE, mark_price=Decimal("-1")),
        replace(RATE, funding_time_ms=-1),
    ],
)
def test_invalid_funding_rejects_entire_batch(tmp_path, invalid):
    with MarketArchive(tmp_path / "history.db") as store:
        with pytest.raises(ValueError):
            store.insert_funding([replace(RATE, funding_time_ms=727), invalid])
        assert store.load_funding("BTCUSDT", 0, 10_000) == ()


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE funding SET rate='broken'",
        "UPDATE funding SET rate='Infinity'",
        "UPDATE funding SET mark_price='-1'",
        "UPDATE funding SET fetched_at_ms=-1",
    ],
)
def test_funding_window_rejects_corrupt_history(tmp_path, damage):
    path = tmp_path / "history.db"
    with MarketArchive(path) as store:
        store.insert_funding([RATE])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(damage)
    with MarketArchive(path) as store, pytest.raises(ValueError):
        store.load_funding("BTCUSDT", 0, 10_000)


def test_unrelated_database_is_left_untouched(tmp_path):
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE ledger (item TEXT)")
        db.execute("INSERT INTO ledger VALUES ('kept')")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        with MarketArchive(path):
            pass
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE sqliteMetadata (item TEXT)",
        "PRAGMA application_id = 10001",
        "PRAGMA user_version = 42",
    ],
)
def test_database_identified_by_other_schema_or_owner_is_untouched(tmp_path, statement):
    path = tmp_path / "foreign.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        MarketArchive(path)
    assert path.read_bytes() == before
