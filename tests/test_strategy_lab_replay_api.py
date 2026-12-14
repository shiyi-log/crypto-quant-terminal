"""HTTP contract for authenticated paper replay reads."""

import os
import uuid
from unittest.mock import Mock, patch

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

import auth_service
from auth_service import Handler
from data_store import DataStore


ROOT = "/api/quant/v1/strategy-lab"
ACCOUNT = f"{ROOT}/accounts/paper_btc"
REPLAY_ID = "a" * 64 + ".0"


def handler(path):
    request = object.__new__(Handler)
    request.path = path
    request._bearer = Mock(return_value="local-session")
    request._send = Mock(side_effect=lambda code, body=None, **kwargs: (code, body, kwargs))
    request._proxy = Mock(side_effect=AssertionError("replay must never reach the trading proxy"))
    return request


@pytest.mark.parametrize(
    "path",
    [f"{ROOT}/accounts", f"{ACCOUNT}/replays", f"{ACCOUNT}/market-relations?replay_id={REPLAY_ID}"],
)
def test_paper_reads_require_a_session_before_touching_the_store(path):
    with (
        patch("auth_service.verify_token", return_value=None),
        patch("auth_service.get_store") as store,
    ):
        code, body, _ = handler(path).do_GET()
    assert (code, body.get("code")) == (401, "session_required")
    store.assert_not_called()


def test_replay_preflight_is_local_and_write_methods_are_rejected():
    with patch("auth_service.get_store") as store:
        assert handler(f"{ACCOUNT}/replays").do_OPTIONS()[0] == 204
        code, body, headers = handler(f"{ACCOUNT}/replays").do_POST()
        assert (code, body.get("code"), headers.get("allow")) == (
            405,
            "method_not_allowed",
            "GET, OPTIONS",
        )
        assert handler(f"{ACCOUNT}/orders").do_GET()[0] == 404
    store.assert_not_called()


@pytest.mark.parametrize(
    "path",
    [
        f"{ROOT}/accounts?environment=live",
        f"{ROOT}/accounts/invalid%2Fscope/replays",
        f"{ACCOUNT}/replays?limit=0",
        f"{ACCOUNT}/replays?limit=101",
        f"{ACCOUNT}/replays?limit=2&limit=3",
        f"{ACCOUNT}/replays?before=9223372036854775808",
        f"{ACCOUNT}/replays?before=0",
        f"{ACCOUNT}/market-relations",
        f"{ACCOUNT}/market-relations?replay_id=forged",
    ],
)
def test_replay_query_rejects_untrusted_scope_and_invalid_bounds(path):
    with (
        patch("auth_service.verify_token", return_value="local-operator"),
        patch("auth_service.get_store") as store,
    ):
        code, body, _ = handler(path).do_GET()
    assert (code, body.get("code")) == (400, "invalid_request")
    store.assert_not_called()


def test_unavailable_database_has_distinct_status_from_empty_success():
    with (
        patch("auth_service.verify_token", return_value="local-operator"),
        patch("auth_service.get_store", side_effect=RuntimeError("private connection details")),
    ):
        code, body, _ = handler(f"{ROOT}/accounts").do_GET()
    assert (code, body.get("code")) == (503, "paper_data_unavailable")
    assert "private connection details" not in str(body)


def test_incompatible_historical_market_metadata_fails_only_the_market_read():
    source = {
        "candle_ms": 1_800_000_000_000,
        "observed_at_ms": 1_800_000_000_005,
        "timeframe": "retired-unknown-interval",
    }
    with (
        patch("auth_service.verify_token", return_value="local-operator"),
        patch("auth_service.get_store"),
        patch("strategy_lab_replay.find_replay_source", return_value=source),
    ):
        code, body, _ = handler(f"{ACCOUNT}/market-relations?replay_id={REPLAY_ID}").do_GET()
    assert (code, body.get("code")) == (503, "market_data_unavailable")


@pytest.mark.parametrize(
    "strategy",
    [
        "s32_cointegration_spread_1h_Fnew_Demo_R50_k1.5_100x_maker",
        "s37_vol_compression_book_filter_R50_k1.5_100x_maker",
    ],
)
def test_versioned_reads_can_resolve_frozen_account_ids_with_decimal_stop_width(strategy):
    expected = {"items": [], "next_before": None}
    with (
        patch("auth_service.verify_token", return_value="local-operator"),
        patch("auth_service.get_store") as store,
        patch("strategy_lab_replay.list_replays", return_value=expected) as read,
    ):
        code, body, _ = handler(f"{ROOT}/accounts/{strategy}/replays").do_GET()
    assert (code, body) == (200, expected)
    read.assert_called_once_with(store.return_value, strategy, limit=30, before=None)


@pytest.fixture
def replay_store():
    dsn = os.getenv("QUANT_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("isolated PostgreSQL test database required")
    test = conninfo_to_dict(dsn)
    app = conninfo_to_dict(os.getenv("QUANT_DATABASE_URL", ""))
    same_location = all(test.get(key) == app.get(key) for key in ("host", "port", "dbname"))
    if "test" not in test.get("dbname", "") or same_location:
        raise RuntimeError("integration test requires an independent test database")
    schema = "quant_replay_http_" + uuid.uuid4().hex
    store = DataStore(dsn=dsn, schema=schema)
    try:
        store.migrate_schema()
        store.initialize()
        yield store
    finally:
        store.close()
        with psycopg.connect(dsn) as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )


def test_authenticated_ledger_and_market_reads_use_the_same_replay_identity(replay_store):
    hour = 3_600_000
    close = 1_800_000_000_000
    decision_candle = close - 300_000
    rule = "b" * 64
    fingerprint = "c" * 64
    btc = "BTC/USDT:USDT"
    strategy = "paper_btc"
    submitted = {
        "order_id": "paper-entry",
        "signal_candle_ms": decision_candle,
        "pair": btc,
        "kind": "entry",
        "direction": 1,
        "side": "long",
    }
    with replay_store._connection() as connection:
        for account in (strategy, "paper_eth"):
            connection.execute(
                """INSERT INTO strategy_sim_accounts
                    (strategy_id, rule_hash, execution_hash, definition, execution, initial_capital, state)
                    VALUES (%s, %s, %s, %s, %s, 10000, %s)""",
                (
                    account,
                    rule,
                    fingerprint,
                    Jsonb({"timeframe": "5m", "label": account}),
                    Jsonb({"leverage": 100}),
                    Jsonb({}),
                ),
            )
        events = (
            (
                "a" * 64,
                "decision",
                decision_candle,
                {
                    "ready": True,
                    "signals": [
                        {"pair": btc, "target_side": 1, "reason": "breakout", "evidence": {}}
                    ],
                },
            ),
            ("d" * 64, "order_submitted", decision_candle, submitted),
            (
                "e" * 64,
                "order_filled",
                close,
                {
                    **submitted,
                    "fill_price": 101.25,
                    "quantity": 0.125,
                    "fill_candle_ms": close,
                },
            ),
            (
                "f" * 64,
                "decision",
                close,
                {
                    "ready": True,
                    "signals": [
                        {"pair": btc, "target_side": None, "reason": "no_signal", "evidence": {}}
                    ],
                },
            ),
        )
        for event_id, kind, candle, payload in events:
            connection.execute(
                """INSERT INTO strategy_sim_events
                    (event_id, strategy_id, event_type, candle_ms, observed_at_ms, rule_hash,
                     data_fingerprint, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    event_id,
                    strategy,
                    kind,
                    candle,
                    candle + 301_000,
                    rule,
                    fingerprint,
                    Jsonb(payload),
                ),
            )
    for pair, factor in ((btc, 1), ("ETH/USDT:USDT", 2)):
        rows = []
        for index in range(169):
            price = factor * (100 + index // 3 + index % 3 / 5)
            rows.append(
                {
                    "timestamp": close - (169 - index) * hour,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": 1,
                    "extras": {"closed": True},
                }
            )
        replay_store.upsert_candles("binance", "futures", pair, "1h", "futures", rows)

    def get(path):
        request = handler(path)
        request._bearer.return_value = auth_service.make_token("test-operator")
        return request.do_GET()

    with patch("auth_service.get_store", return_value=replay_store):
        assert get(f"{ROOT}/accounts")[0] == 200
        status, page, _ = get(f"{ACCOUNT}/replays?limit=1")
        assert status == 200 and [item["outcome"] for item in page["items"]] == ["skipped"]
        status, earlier, _ = get(f"{ACCOUNT}/replays?limit=1&before={page['next_before']}")
        assert status == 200
        (replay,) = earlier["items"]
        assert replay["id"] == REPLAY_ID and replay["outcome"] == "filled"
        (filled,) = (step for step in replay["steps"] if step["kind"] == "order_filled")
        assert (filled["id"], filled["price"], filled["quantity"]) == ("e" * 64, "101.25", "0.125")
        status, market, _ = get(f"{ACCOUNT}/market-relations?replay_id={REPLAY_ID}")
        assert status == 200 and market["window_end_ms"] == close
        assert market["edges"][0]["correlation"] == pytest.approx(1)
        assert market["edges"][0]["sample_count"] == 168
        assert get(f"{ROOT}/accounts/paper_eth/market-relations?replay_id={REPLAY_ID}")[0] == 404
        assert get(f"{ROOT}/accounts/paper_eth/replays")[1]["items"] == []
    with replay_store._connection() as connection:
        assert (
            connection.execute("SELECT count(*) AS total FROM strategy_sim_events").fetchone()[
                "total"
            ]
            == 4
        )
