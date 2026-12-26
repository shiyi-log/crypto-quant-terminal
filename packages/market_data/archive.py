"""Append-only SQLite archive for Binance USDⓈ-M public candles and funding."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

from .models import INTERVAL_MS, Candle, FundingRate, Interval, decimal_value


def _check_schema(db: sqlite3.Connection, version: int) -> None:
    columns = {
        "archive_metadata": ("source version", "source"),
        "candles": (
            "symbol interval kind open_time_ms close_time_ms open high low close "
            "base_volume quote_volume trade_count"
            + (" taker_buy_base taker_buy_quote" if version == 2 else ""),
            "symbol interval kind open_time_ms",
        ),
        "funding": (
            "symbol funding_time_ms rate mark_price fetched_at_ms",
            "symbol funding_time_ms",
        ),
    }
    integers = {
        "version", "open_time_ms", "close_time_ms",
        "trade_count", "funding_time_ms", "fetched_at_ms",
    }
    for table, (names, primary_key) in columns.items():
        keys = {name: index for index, name in enumerate(primary_key.split(), start=1)}
        expected = [
            (name, "INTEGER" if name in integers else "TEXT", keys.get(name, 0))
            for name in names.split()
        ]
        actual = db.execute(
            "SELECT name, type, pk FROM pragma_table_xinfo(?) ORDER BY cid", (table,)
        )
        if actual.fetchall() != expected:
            raise ValueError(f"unsupported market archive schema for {table}")


def _initialize(db: sqlite3.Connection) -> None:
    # 归属核验、建表或升级使用同一写事务，避免并发打开时重复加列。
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (
            db.execute("PRAGMA application_id").fetchone()[0]
            or db.execute("PRAGMA user_version").fetchone()[0]
        ):
            raise ValueError("database already belongs to another application")
        objects = set(
            db.execute(
                "SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_autoindex_*'"
            )
        )
        if objects:
            if objects != {("table", name) for name in ("archive_metadata", "candles", "funding")}:
                raise ValueError("not a supported Binance USD-M market archive")
            metadata = db.execute("SELECT * FROM archive_metadata").fetchall()
            if metadata not in ([("binance_usdm", 1)], [("binance_usdm", 2)]):
                raise ValueError("not a supported Binance USD-M market archive")
            version = metadata[0][1]
            _check_schema(db, version)
            if version == 1:
                # 旧版未保存主动买入量。保留 NULL 表示未知，不能用零替代。
                db.execute("ALTER TABLE candles ADD COLUMN taker_buy_base TEXT")
                db.execute("ALTER TABLE candles ADD COLUMN taker_buy_quote TEXT")
                db.execute("UPDATE archive_metadata SET version = 2")
            return
        db.execute("CREATE TABLE archive_metadata (source TEXT PRIMARY KEY, version INTEGER)")
        db.execute("INSERT INTO archive_metadata VALUES ('binance_usdm', 2)")
        # TEXT preserves all significant digits and the exchange's original scale.
        db.execute("""
            CREATE TABLE candles (
                symbol TEXT NOT NULL, interval TEXT NOT NULL, kind TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL, close_time_ms INTEGER NOT NULL,
                open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
                base_volume TEXT NOT NULL, quote_volume TEXT, trade_count INTEGER,
                taker_buy_base TEXT, taker_buy_quote TEXT,
                PRIMARY KEY (symbol, interval, kind, open_time_ms)
            ) WITHOUT ROWID
        """)
        db.execute("""
            CREATE TABLE funding (
                symbol TEXT NOT NULL, funding_time_ms INTEGER NOT NULL,
                rate TEXT NOT NULL, mark_price TEXT, fetched_at_ms INTEGER NOT NULL,
                PRIMARY KEY (symbol, funding_time_ms)
            ) WITHOUT ROWID
        """)


def _check_candle(row: Candle) -> None:
    step = INTERVAL_MS.get(row.interval)
    if (
        not row.symbol
        or row.kind not in ("trade", "mark")
        or not step
        or row.is_closed is not True
        or type(row.open_time_ms) is not int
        or type(row.close_time_ms) is not int
        or row.open_time_ms < 0
        or row.open_time_ms % step
        or row.close_time_ms != row.open_time_ms + step - 1
    ):
        raise ValueError("expected a complete, aligned, closed candle")
    if (
        any(
            not value.is_finite() or value <= 0
            for value in (row.open, row.high, row.low, row.close)
        )
        or row.low > min(row.open, row.close)
        or row.high < max(row.open, row.close)
        or not row.base_volume.is_finite()
        or row.base_volume < 0
        or row.kind == "trade"
        and (row.quote_volume is None or row.trade_count is None)
        or row.kind == "mark"
        and (row.base_volume != 0 or row.quote_volume is not None or row.trade_count is not None)
        or row.quote_volume is not None
        and (not row.quote_volume.is_finite() or row.quote_volume < 0)
        or row.taker_buy_base is not None
        and (not row.taker_buy_base.is_finite() or row.taker_buy_base < 0
             or row.taker_buy_base > row.base_volume)
        or row.taker_buy_quote is not None
        and (not row.taker_buy_quote.is_finite() or row.taker_buy_quote < 0
             or row.quote_volume is None or row.taker_buy_quote > row.quote_volume)
        or row.kind == "mark"
        and (row.taker_buy_base is not None or row.taker_buy_quote is not None)
        or row.trade_count is not None
        and (type(row.trade_count) is not int or row.trade_count < 0)
    ):
        raise ValueError("invalid candle prices, volume or trade count")


def _check_funding(row: FundingRate) -> None:
    if (
        not row.symbol
        or not row.rate.is_finite()
        or type(row.funding_time_ms) is not int
        or row.funding_time_ms < 0
        or type(row.fetched_at_ms) is not int
        or row.fetched_at_ms < 0
        or row.mark_price is not None
        and (not row.mark_price.is_finite() or row.mark_price <= 0)
    ):
        raise ValueError("invalid funding observation")


class MarketArchive:
    """Each insert call is atomic. Window bounds use inclusive start and exclusive end."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        try:
            _initialize(self._db)
        except BaseException:
            self._db.close()
            raise

    def __enter__(self) -> MarketArchive:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def load_candles(
        self,
        symbol: str,
        interval: Interval,
        kind: str,
        start_ms: int,
        end_ms: int,
    ) -> tuple[Candle, ...]:
        rows = self._db.execute(
            """
            SELECT open_time_ms, close_time_ms, open, high, low, close,
                   base_volume, quote_volume, trade_count, taker_buy_base, taker_buy_quote
            FROM candles WHERE symbol=? AND interval=? AND kind=?
              AND open_time_ms>=? AND open_time_ms<? ORDER BY open_time_ms
        """,
            (symbol, interval, kind, start_ms, end_ms),
        )
        result = []
        for start, end, o, h, low, c, base, quote, trades, buy_base, buy_quote in rows:
            candle = Candle(
                symbol,
                interval,
                start,
                end,
                decimal_value(o, "open"),
                decimal_value(h, "high"),
                decimal_value(low, "low"),
                decimal_value(c, "close"),
                decimal_value(base, "base_volume"),
                decimal_value(quote, "quote_volume") if quote is not None else None,
                trades,
                True,
                kind,
                decimal_value(buy_base, "taker_buy_base") if buy_base is not None else None,
                decimal_value(buy_quote, "taker_buy_quote") if buy_quote is not None else None,
            )
            _check_candle(candle)
            result.append(candle)
        return tuple(result)

    def insert_candles(self, rows: Iterable[Candle]) -> int:
        count = 0
        with self._db:
            for row in rows:
                _check_candle(row)
                key = (row.symbol, row.interval, row.kind, row.open_time_ms)
                cursor = self._db.execute(
                    """
                    INSERT INTO candles (
                        symbol, interval, kind, open_time_ms, close_time_ms, open, high, low,
                        close, base_volume, quote_volume, trade_count,
                        taker_buy_base, taker_buy_quote
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (symbol, interval, kind, open_time_ms) DO NOTHING
                """,
                    (
                        *key,
                        row.close_time_ms,
                        str(row.open),
                        str(row.high),
                        str(row.low),
                        str(row.close),
                        str(row.base_volume),
                        str(row.quote_volume) if row.quote_volume is not None else None,
                        row.trade_count,
                        str(row.taker_buy_base) if row.taker_buy_base is not None else None,
                        str(row.taker_buy_quote) if row.taker_buy_quote is not None else None,
                    ),
                )
                if not cursor.rowcount:
                    (previous,) = self.load_candles(*key, row.open_time_ms + 1)
                    if previous != row:
                        raise ValueError(f"candle conflict at {key}")
                count += cursor.rowcount
        return count

    def load_funding(self, symbol: str, start_ms: int, end_ms: int) -> tuple[FundingRate, ...]:
        rows = self._db.execute(
            """
            SELECT funding_time_ms, rate, mark_price, fetched_at_ms FROM funding
            WHERE symbol=? AND funding_time_ms>=? AND funding_time_ms<? ORDER BY funding_time_ms
        """,
            (symbol, start_ms, end_ms),
        )
        result = []
        for ts, rate, mark, fetched in rows:
            event = FundingRate(
                symbol,
                ts,
                decimal_value(rate, "rate"),
                decimal_value(mark, "mark_price") if mark is not None else None,
                fetched,
            )
            _check_funding(event)
            result.append(event)
        return tuple(result)

    def insert_funding(self, rows: Iterable[FundingRate]) -> int:
        count = 0
        with self._db:
            for row in rows:
                _check_funding(row)
                key = (row.symbol, row.funding_time_ms)
                cursor = self._db.execute(
                    """
                    INSERT INTO funding VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (symbol, funding_time_ms) DO NOTHING
                """,
                    (
                        *key,
                        str(row.rate),
                        str(row.mark_price) if row.mark_price is not None else None,
                        row.fetched_at_ms,
                    ),
                )
                if not cursor.rowcount:
                    (previous,) = self.load_funding(*key, row.funding_time_ms + 1)
                    if previous != replace(row, fetched_at_ms=previous.fetched_at_ms):
                        raise ValueError(f"funding conflict at {key}")
                count += cursor.rowcount
        return count
