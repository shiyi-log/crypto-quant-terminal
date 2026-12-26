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
FLOW = replace(
    FIRST,
    taker_buy_base=Decimal("12.00000000000000000000100"),
    taker_buy_quote=Decimal("20.00000000000000000000200"),
)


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


def test_taker_volumes_preserve_precision_and_scale_on_reopen(tmp_path):
    path = tmp_path / "history.db"
    with MarketArchive(path) as store:
        assert store.insert_candles([FLOW, FLOW]) == 1
    with MarketArchive(path) as store:
        (row,) = store.load_candles("BTCUSDT", "15m", "trade", 0, 900_000)
        assert str(row.taker_buy_base) == "12.00000000000000000000100"
        assert str(row.taker_buy_quote) == "20.00000000000000000000200"
        assert store.insert_candles([FLOW]) == 0


@pytest.mark.parametrize(
    "changed",
    [
        replace(FLOW, taker_buy_base=Decimal("12")),
        replace(FLOW, taker_buy_quote=Decimal("20")),
        FIRST,
    ],
)
def test_changed_or_missing_taker_evidence_rolls_back_batch(tmp_path, changed):
    with MarketArchive(tmp_path / "history.db") as store:
        store.insert_candles([FLOW])
        with pytest.raises(ValueError, match="candle conflict"):
            store.insert_candles([SECOND, changed])
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 1_800_000) == (FLOW,)


def _create_v1_archive(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE archive_metadata (source TEXT PRIMARY KEY, version INTEGER);
            INSERT INTO archive_metadata VALUES ('binance_usdm', 1);
            CREATE TABLE candles (
                symbol TEXT NOT NULL, interval TEXT NOT NULL, kind TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL, close_time_ms INTEGER NOT NULL,
                open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
                base_volume TEXT NOT NULL, quote_volume TEXT, trade_count INTEGER,
                PRIMARY KEY (symbol, interval, kind, open_time_ms)
            ) WITHOUT ROWID;
            INSERT INTO candles VALUES (
                'BTCUSDT', '15m', 'trade', 0, 899999, '1.00000000000000000000001', '2',
                '1', '1.75', '123.456700', '210.000000000000000004', 30
            );
            CREATE TABLE funding (
                symbol TEXT NOT NULL, funding_time_ms INTEGER NOT NULL,
                rate TEXT NOT NULL, mark_price TEXT, fetched_at_ms INTEGER NOT NULL,
                PRIMARY KEY (symbol, funding_time_ms)
            ) WITHOUT ROWID;
            INSERT INTO funding VALUES ('BTCUSDT', 1000, '-0.000000000000000001', NULL, 12345);
        """)


def test_v1_archive_keeps_unknown_taker_volumes_distinct_from_zero(tmp_path):
    path = tmp_path / "history.db"
    _create_v1_archive(path)
    zeros = dict(taker_buy_base=Decimal("0"), taker_buy_quote=Decimal("0"))
    with MarketArchive(path) as store:
        assert store.insert_candles([FIRST]) == 0
        with pytest.raises(ValueError, match="candle conflict"):
            store.insert_candles([replace(FIRST, **zeros)])
        assert store.insert_candles([replace(SECOND, **zeros)]) == 1
    with MarketArchive(path) as store:
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 1_800_000) == (
            FIRST, replace(SECOND, **zeros),
        )
        assert store.load_funding("BTCUSDT", 0, 10_000) == (RATE,)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM archive_metadata").fetchall() == [("binance_usdm", 2)]


@pytest.mark.parametrize(
    "statement",
    ["ALTER TABLE candles ADD COLUMN extra TEXT", "PRAGMA application_id = 111"],
)
def test_unexpected_v1_archive_is_not_upgraded(tmp_path, statement):
    path = tmp_path / "foreign.db"
    _create_v1_archive(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        MarketArchive(path)
    assert path.read_bytes() == before


def test_v1_upgrade_is_atomic_if_version_update_fails(tmp_path):
    from packages.market_data.archive import _initialize

    path = tmp_path / "history.db"
    _create_v1_archive(path)

    def deny_version_update(action, table, column, database, origin):
        if action == sqlite3.SQLITE_UPDATE and table == "archive_metadata":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(path)) as db:
        db.set_authorizer(deny_version_update)
        with pytest.raises(sqlite3.DatabaseError):
            _initialize(db)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version FROM archive_metadata").fetchone() == (1,)
        assert len(db.execute("PRAGMA table_info(candles)").fetchall()) == 12
    with MarketArchive(path) as store:
        assert store.load_candles("BTCUSDT", "15m", "trade", 0, 900_000) == (FIRST,)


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
