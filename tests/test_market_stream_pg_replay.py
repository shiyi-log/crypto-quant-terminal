"""Test closed-candle spool recovery using a disposable PostgreSQL schema."""

import asyncio
import os
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
import pytest

from core.storage.data_store import DataStore
from core.market.collection.market_stream import MarketCollector, StreamConfig


PAIR = "BTC/USDT:USDT"
OPEN_MS = 1700000100000
CLOSE_EVENT_MS = 1700000400010
WS_SOURCE = "live:binance-ws-klines"


@pytest.fixture
def candle_store(tmp_path):
    dsn = os.getenv("QUANT_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("isolated PostgreSQL test database required")
    config = conninfo_to_dict(dsn)
    production = conninfo_to_dict(os.getenv("QUANT_DATABASE_URL", ""))
    location = ("host", "port", "dbname")
    if config.get("dbname") not in {"quant_test", "quant_ci"} or (
        production and all(config.get(key) == production.get(key) for key in location)
    ):
        raise RuntimeError("QUANT_TEST_DATABASE_URL must point to a dedicated test database")

    schema = "market_stream_replay_" + uuid.uuid4().hex
    store = DataStore(root=tmp_path, dsn=dsn, schema=schema)
    try:
        store.migrate_schema()
        yield store
    finally:
        store.close()
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


def _stored_facts(store):
    with store._connection() as conn:
        candles = conn.execute(
            """SELECT candle_type, timestamp, close, volume, source_key, extras
               FROM candles WHERE exchange='binance' AND market='futures'
                 AND pair=%s AND timeframe='5m' ORDER BY candle_type, timestamp""",
            (PAIR,),
        ).fetchall()
        summaries = conn.execute(
            """SELECT candle_type, rows, first_timestamp, last_timestamp
               FROM candle_datasets WHERE exchange='binance' AND market='futures'
                 AND pair=%s AND timeframe='5m' ORDER BY candle_type""",
            (PAIR,),
        ).fetchall()
    return candles, summaries


def _assert_datasets(store, *candle_types):
    candles, summaries = _stored_facts(store)
    assert [row["candle_type"] for row in candles] == list(candle_types)
    for row in candles:
        assert (row["timestamp"], row["close"], row["volume"], row["source_key"]) == (
            OPEN_MS, 102.0, 12.34, WS_SOURCE,
        )
        extras = row["extras"]
        assert extras["closed"] is True
        assert extras["live_event_timestamp"] == CLOSE_EVENT_MS
        assert extras["quote_volume"] == 1234.5
        assert extras["num_trades"] == 42
        assert extras["taker_buy_base"] == "7.8900"
        assert extras["taker_buy_quote"] == 600.0
    assert summaries == [
        {"candle_type": kind, "rows": 1, "first_timestamp": OPEN_MS, "last_timestamp": OPEN_MS}
        for kind in candle_types
    ]


def test_closed_futures_spool_replays_after_orderflow_transaction_rolls_back(candle_store, tmp_path):
    """Keep the batch until both commits, without counting futures twice on replay."""
    config = StreamConfig(pairs=(PAIR,), spool_dir=tmp_path / "spool")
    message = {
        "stream": "btcusdt@kline_5m",
        "data": {
            "e": "kline", "E": CLOSE_EVENT_MS, "s": "BTCUSDT",
            "k": {
                "t": OPEN_MS, "T": OPEN_MS + 299_999, "s": "BTCUSDT", "i": "5m", "x": True,
                "o": "100", "h": "103", "l": "99", "c": "102", "v": "12.3400",
                "q": "1234.50", "n": 42, "V": "7.8900", "Q": "600.00",
            },
        },
    }

    async def reject_network(*_args, **_kwargs):
        pytest.fail("spool recovery test must not fetch exchange data")

    async def run():
        collector = MarketCollector(config, candle_store, baseline_fetcher=reject_network)
        await collector.receive(message)
        (batch,) = collector.spool.pending()
        _assert_datasets(candle_store)

        # Fail inside the real orderflow transaction, after its candle upsert
        # but before the summary commits. The futures transaction already committed.
        with candle_store._connection() as conn:
            conn.execute("""ALTER TABLE candle_datasets ADD CONSTRAINT reject_orderflow_summary
                            CHECK (candle_type <> 'orderflow')""")
        assert await collector.flush_spool() is False
        assert collector.spool.pending() == [batch]
        (failure,) = collector.spool.write_failures()
        assert (failure["batch"], failure["attempts"], failure["error_kind"]) == (
            batch.name, 1, "CheckViolation",
        )
        _assert_datasets(candle_store, "futures")

        with candle_store._connection() as conn:
            conn.execute("ALTER TABLE candle_datasets DROP CONSTRAINT reject_orderflow_summary")
        candle_store.close()
        restarted_store = DataStore(root=tmp_path, dsn=candle_store.dsn, schema=candle_store.schema)
        try:
            restarted = MarketCollector(config, restarted_store, baseline_fetcher=reject_network)
            assert restarted.spool.pending() == [batch]
            assert await restarted.flush_spool() is True
            assert restarted.spool.pending() == []
            assert restarted.spool.write_failures() == []
            _assert_datasets(restarted_store, "futures", "orderflow")

            later_rest_snapshot = {
                "timestamp": OPEN_MS, "open": 100, "high": 103, "low": 89, "close": 90, "volume": 1,
                "extras": {"closed": True, "live_snapshot_timestamp": CLOSE_EVENT_MS + 600_000},
            }
            for kind in ("futures", "orderflow"):
                assert restarted_store.upsert_candles(
                    "binance", "futures", PAIR, "5m", kind, [later_rest_snapshot],
                    source_key="test:rest-snapshot",
                ) == 0
            _assert_datasets(restarted_store, "futures", "orderflow")
        finally:
            restarted_store.close()

    asyncio.run(run())
