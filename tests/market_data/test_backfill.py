import asyncio
import json

import pytest

import run
from packages.market_data.binance import BinanceUsdMSource, PublicDataUnavailable
from packages.market_data.models import INTERVAL_MS

HOUR = 3_600_000
DAY = HOUR * 24
END = 20_000 * DAY
NOW = END + 2 * HOUR + 1_234


class PublicFeed:
    def __init__(self):
        self.omit = set()
        self.duplicate = False
        self.funding_offsets = (0, 8, 12, 16, 20, 21, 22, 23)
        self.requests = []

    async def get(self, path, params=None):
        if path == "/fapi/v1/time":
            return {"serverTime": NOW}
        if path == "/fapi/v1/exchangeInfo":
            return {
                "symbols": [
                    {
                        "symbol": symbol,
                        "quoteAsset": "USDT",
                        "marginAsset": "USDT",
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "onboardDate": END - age * DAY,
                        "filters": [],
                    }
                    for symbol, age in (("NEWUSDT", 10), ("ETHUSDT", 200), ("BTCUSDT", 500))
                ]
            }
        if path == "/fapi/v1/ticker/24hr":
            return [
                {"symbol": symbol, "quoteVolume": volume, "closeTime": NOW - 1}
                for symbol, volume in (("NEWUSDT", "99"), ("BTCUSDT", "70"), ("ETHUSDT", "5"))
            ]
        self.requests.append((path, params))
        start, end = params["startTime"], params["endTime"]
        if path == "/fapi/v1/fundingRate":
            return [
                {
                    "symbol": params["symbol"],
                    "fundingTime": t,
                    "fundingRate": "-0.000001",
                    "markPrice": "1.00002",
                }
                for t in (start + i * HOUR + 1 for i in self.funding_offsets)
                if t <= end
            ]
        if path not in ("/fapi/v1/klines", "/fapi/v1/markPriceKlines"):
            raise AssertionError(path)
        step = INTERVAL_MS[params["interval"]]
        rows = [
            [t, "1", "2", "1", "1.25", "10", t + step - 1, "12", 3, "1", "1", "0"]
            for t in range(start, end + 1, step)
            if (path, step, t) not in self.omit
        ]
        if self.duplicate and path.endswith("/klines") and step == HOUR:
            rows[1] = rows[0]
        return rows[: params["limit"]]


def backfill(directory, feed, **overrides):
    from apps.collector.backfill import backfill_market

    options = {"directory": directory, "days": 1, "limit": 1, "apply": True, **overrides}
    return asyncio.run(backfill_market(BinanceUsdMSource(feed), **options))


def test_cli_rejects_disabled_market_data_before_creating_archive(tmp_path, capsys):
    config = tmp_path / "disabled.toml"
    config.write_text("[market_data]\nenabled = false\n")
    with pytest.raises(SystemExit):
        run.main(["backfill", "--config", str(config), "--directory", str(tmp_path / "unused")])
    assert "market data disabled" in capsys.readouterr().err
    assert not (tmp_path / "unused").exists()


def test_preview_selects_eligible_volume_leaders_without_writing(tmp_path):
    feed = PublicFeed()
    report = backfill(tmp_path / "data", feed, apply=False)
    assert report["symbols"] == ["BTCUSDT"]
    assert report["expected_candles"] == 254
    assert not (tmp_path / "data").exists()
    assert feed.requests == []


def test_exchange_closed_windows_and_variable_funding_are_replayable(tmp_path):
    from packages.market_data.archive import MarketArchive

    feed = PublicFeed()
    report = backfill(tmp_path, feed)
    assert report["status"] == "complete"
    assert report["inserted_candles"] == report["candles"] == 254
    assert report["funding_events"] == 8
    with MarketArchive(tmp_path / "market.sqlite3") as store:
        d = store.load_candles("BTCUSDT", "1d", "mark", 0, NOW)
        assert len(d) == 1 and d[0].close_time_ms == END - 1
        m = store.load_candles("BTCUSDT", "15m", "trade", 0, NOW)
        assert len(m) == 96 and m[-1].close_time_ms == END + 2 * HOUR - 1
        funding = store.load_funding("BTCUSDT", 0, NOW)
        assert funding[0].funding_time_ms == END - DAY + 2 * HOUR + 1
        assert funding[-1].funding_time_ms == END + HOUR + 1
    feed.requests.clear()
    again = backfill(tmp_path, feed, resume=True)
    assert again["inserted_candles"] == again["inserted_funding"] == 0
    assert again["status"] == "complete"
    assert all(path.endswith("fundingRate") for path, _ in feed.requests)
    assert json.loads((tmp_path / "report.json").read_text()) == again


def test_single_retry_repairs_a_transient_gap_before_existing_later_rows(tmp_path):
    missing = END - 11 * HOUR

    class TransientGap(PublicFeed):
        async def get(self, path, params=None):
            data = await super().get(path, params)
            if path == "/fapi/v1/klines" and params["interval"] == "15m":
                self.omit.clear()
            return data

    feed = TransientGap()
    feed.omit.add(("/fapi/v1/klines", 900_000, missing))
    report = backfill(tmp_path, feed)
    assert report["status"] == "complete"
    assert report["inserted_candles"] == report["expected_candles"]
    requests = [
        (params["startTime"], params["endTime"])
        for path, params in feed.requests
        if path == "/fapi/v1/klines" and params["interval"] == "15m"
    ]
    assert requests == [(END - DAY + 2 * HOUR, END + 2 * HOUR - 1), (missing, missing + 899_999)]


def test_sparse_page_bounds_retries_and_reports_all_remaining_gaps(tmp_path):
    feed = PublicFeed()
    missing = [END - i * HOUR for i in (11, 6, 3)]
    feed.omit.update(("/fapi/v1/klines", 900_000, t) for t in missing)
    report = backfill(tmp_path, feed)
    assert report["status"] == "incomplete" and report["missing_candles"] == len(missing)
    assert report["issues"][0]["missing_ranges_ms"] == [[t, t + 900_000] for t in missing]
    assert sum(
        path == "/fapi/v1/klines" and params["interval"] == "15m"
        for path, params in feed.requests
    ) == 2


def test_repair_requests_only_the_missing_closed_candle(tmp_path):
    feed = PublicFeed()
    missing_open = END - 11 * HOUR
    feed.omit.add(("/fapi/v1/klines", 900_000, missing_open))
    first = backfill(tmp_path, feed)
    assert first["status"] == "incomplete" and first["missing_candles"] == 1
    assert first["issues"][0]["missing_ranges_ms"] == [[missing_open, missing_open + 900_000]]
    assert sum(
        path == "/fapi/v1/klines" and params["interval"] == "15m"
        for path, params in feed.requests
    ) == 2
    feed.omit.clear()
    feed.requests.clear()
    second = backfill(tmp_path, feed, resume=True)
    assert second["status"] == "complete" and second["inserted_candles"] == 1
    assert [
        (params["startTime"], params["endTime"])
        for path, params in feed.requests
        if path.endswith("/klines")
    ] == [(missing_open, missing_open + 899_999)]


@pytest.mark.parametrize(
    "last_hour,tail,expected",
    [(1003, False, "incomplete"), (1007, False, "complete"), (1003, True, "complete")],
)
def test_full_funding_page_continuation(tmp_path, last_hour, tail, expected):
    end = END + 2 * HOUR
    start = end - 42 * DAY
    last = start + last_hour * HOUR + 1

    class PagedFunding(PublicFeed):
        async def get(self, path, params=None):
            if path.endswith("fundingRate") and params["startTime"] > start:
                if not tail:
                    self.requests.append((path, params))
                    return []
                self.funding_offsets = range(1, 5)
            return await super().get(path, params)

    feed = PagedFunding()
    feed.funding_offsets = range(last_hour - 999, last_hour + 1)
    report = backfill(tmp_path, feed, days=42)
    assert report["funding_events"] == (1004 if tail else 1000)
    assert [
        (params["startTime"], params["endTime"])
        for path, params in feed.requests
        if path.endswith("fundingRate")
    ] == [(start, end - 1), (last + 1, end - 1)]
    assert report["status"] == expected
    if expected == "incomplete":
        assert report["funding_verified_symbols"] == []
        assert "empty funding continuation" in report["issues"][0]["error"]
    else:
        assert report["funding_verified_symbols"] == ["BTCUSDT"]


def test_reject_duplicate_page_and_incomplete_funding(tmp_path):
    feed = PublicFeed()
    feed.duplicate = True
    feed.funding_offsets = (0, 16)
    report = backfill(tmp_path, feed)
    assert report["status"] == "incomplete"
    assert report["missing_candles"] == 24
    assert report["issues"] and report["funding_events"] == 2


def test_binance_restriction_halts_batch_without_substituting_records(tmp_path):
    class Unavailable(PublicFeed):
        async def get(self, path, params=None):
            if path.endswith("klines"):
                raise PublicDataUnavailable(451, "region_unavailable", path)
            return await super().get(path, params)

    report = backfill(tmp_path, Unavailable())
    assert report["status"] == "incomplete"
    assert report["missing_candles"] == 254
    assert "region_unavailable" in json.dumps(report["issues"])


def test_tls_error_halts_batch_and_counts_remaining_local_coverage(tmp_path):
    class TlsFailure(PublicFeed):
        async def get(self, path, params=None):
            if path == "/fapi/v1/klines":
                self.requests.append((path, params))
                raise PublicDataUnavailable(None, "tls_error", path)
            return await super().get(path, params)

    seed = PublicFeed()
    seed.omit.add(("/fapi/v1/klines", 900_000, END - 11 * HOUR))
    backfill(tmp_path, seed, limit=2)
    feed = TlsFailure()
    result = backfill(tmp_path, feed, limit=2, resume=True)
    assert [path for path, _ in feed.requests] == ["/fapi/v1/klines"]
    assert result["status"] == "incomplete"
    assert "tls_error" in result["issues"][0]["error"]
    assert result["missing_candles"] == 2 and result["candles"] == 506
    assert result["funding_events"] == 16
    assert result["funding_verified_symbols"] == []


def test_partial_resume_preserves_unvisited_local_coverage(tmp_path):
    class Limited(PublicFeed):
        async def get(self, path, params=None):
            if path.endswith("fundingRate"):
                raise PublicDataUnavailable(429, "rate_limited", path)
            return await super().get(path, params)

    backfill(tmp_path, PublicFeed(), limit=2)
    result = backfill(tmp_path, Limited(), limit=2, resume=True)
    assert result["status"] == "incomplete"
    assert result["missing_candles"] == 0 and result["candles"] == 508
    assert result["funding_events"] == 16
    assert result["funding_verified_symbols"] == []


def test_preserve_pinned_universe_and_reject_truncated_resume(tmp_path):
    backfill(tmp_path, PublicFeed(), limit=2)
    path = tmp_path / "universe.json"
    original = json.loads(path.read_text())
    with pytest.raises(ValueError, match="resume"):
        backfill(tmp_path, PublicFeed())
    assert json.loads(path.read_text()) == original
    del original["candidates"]["ETHUSDT"]
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match="plan"):
        backfill(tmp_path, PublicFeed(), resume=True)


def test_resume_reports_damaged_rows_instead_of_accepting_timestamp_alone(tmp_path):
    import sqlite3
    from contextlib import closing

    backfill(tmp_path, PublicFeed())
    with closing(sqlite3.connect(tmp_path / "market.sqlite3")) as db, db:
        db.execute("UPDATE candles SET base_volume='-1' WHERE interval='1d' AND kind='trade'")
    result = backfill(tmp_path, PublicFeed(), resume=True)
    assert result["status"] == "incomplete"
    assert result["issues"][0]["series"] == "trade:1d"
    assert result["candles"] == 253


def test_default_window_crosses_multiple_pages_with_exact_endpoints(tmp_path):
    feed = PublicFeed()
    feed.funding_offsets = range(0, 720, 8)
    report = backfill(tmp_path, feed, days=30)
    assert report["status"] == "complete" and report["candles"] == 7620
    assert report["funding_verified_symbols"] == ["BTCUSDT"]
    pages = [
        (params["startTime"], params["endTime"])
        for path, params in feed.requests
        if path.endswith("/klines") and params["interval"] == "15m"
    ]
    assert len(pages) >= 2
    assert pages[0][0] == END + 2 * HOUR - 30 * DAY and pages[-1][1] == END + 2 * HOUR - 1
    assert all(a[1] + 1 == b[0] for a, b in zip(pages, pages[1:]))


def test_concurrent_write_cannot_replace_current_report(tmp_path):
    import fcntl

    with (tmp_path / ".backfill.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            backfill(tmp_path, PublicFeed())
        assert not (tmp_path / "report.json").exists()
