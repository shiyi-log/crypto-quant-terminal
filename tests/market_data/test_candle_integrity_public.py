"""Exercise the public watcher through the real USD-M parser without network I/O."""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from packages.market_data.binance import BinanceUsdMSource, PublicDataUnavailable
from tools.candle_integrity_public import read_public_snapshot
from tools.candle_integrity_runtime import inspect_window

MIDNIGHT = 1_728_000_000_000
NOW = MIDNIGHT + 20_000


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text("[strategy]\nuniverse_size=1\nlong_target_count=1\nshort_target_count=1\n")
    monkeypatch.setenv("QUANT_CONFIG_FILE", str(path))
    return path


class PublicTransport:
    def __init__(self, issue=None, *, symbols=("BTCUSDT",), bars=2):
        self.issue = issue
        self.symbols = symbols
        self.bars = bars
        self.windows = []

    async def get(self, path, params=None):
        if self.issue == "disabled":
            pytest.fail("disabled public source was called")
        if path == "/fapi/v1/time":
            return {"serverTime": NOW}
        if path == "/fapi/v1/exchangeInfo":
            return {
                "symbols": [
                    {
                        "symbol": symbol,
                        "status": "TRADING",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                        "marginAsset": "USDT",
                        "onboardDate": 1,
                    }
                    for symbol in self.symbols
                ]
            }
        if path == "/fapi/v1/ticker/24hr":
            return [{"symbol": s, "quoteVolume": "200", "closeTime": NOW} for s in self.symbols]
        assert path in ("/fapi/v1/klines", "/fapi/v1/markPriceKlines")
        self.windows.append((path, params))
        if self.issue in (418, 429):
            raise PublicDataUnavailable(self.issue, "restricted", path)
        step = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}[
            params["interval"]
        ]
        # Include a forming candle to ensure it never contributes to the closed window.
        rows = [
            [ts, "1", "2", "1", "1", "10", ts + step - 1, "12.34", 9, "5", "5", "0"]
            for ts in range(MIDNIGHT - self.bars * step, MIDNIGHT + step, step)
        ]
        if path == "/fapi/v1/klines" and params["interval"] == "15m":
            if self.issue == "missing":
                rows.pop(0)
            if self.issue == "short":
                rows[0][6] -= 1
            if self.issue == "timeout":
                raise TimeoutError("private detail")
        return rows


def collect(transport, local_time=NOW):
    source = BinanceUsdMSource(transport, clock_ms=lambda: local_time * 1_000_000)
    return asyncio.run(read_public_snapshot(window_bars=2, source=source))


def test_exchange_time_bounds_each_trade_and_mark_series_to_closed_slots(config):
    transport = PublicTransport()
    snapshot = collect(transport)
    assert snapshot["snapshot_scope"] == "binance_usdm_public"
    assert snapshot["exchange_time_ms"] == NOW
    datasets = snapshot["datasets"]
    assert len(datasets) == 8
    for item in datasets:
        assert item["pair"] == "BTC/USDT:USDT"
        assert len(item["rows"]) == 2
        assert item["rows"][-1]["timestamp"] < MIDNIGHT
        extras = item["rows"][0]["extras"]
        assert extras["closed"] is True
        if item["candle_type"] == "mark":
            assert extras == {"closed": True}
        else:
            assert item["candle_type"] == "futures"
            assert extras["num_trades"] == 9 and str(extras["quote_volume"]) == "12.34"
    assert (
        "/fapi/v1/klines",
        {
            "symbol": "BTCUSDT",
            "interval": "15m",
            "limit": 2,
            "startTime": 1_727_998_200_000,
            "endTime": 1_727_999_999_999,
        },
    ) in transport.windows
    assert len({(path, params["interval"]) for path, params in transport.windows}) == 8


def test_missing_leading_candle_does_not_shrink_expected_window(config):
    item = next(
        d
        for d in collect(PublicTransport("missing"))["datasets"]
        if d["timeframe"] == "15m" and d["candle_type"] == "futures"
    )
    coverage = inspect_window(item["rows"], item["check_window"], interval=900_000, as_of_ms=NOW)
    assert coverage["expected_closed_rows"] == 2
    assert coverage["missing_closed_rows"] == 1


@pytest.mark.parametrize("issue", ["short", "timeout"])
def test_malformed_or_timed_out_series_keeps_identity_and_does_not_hide_other_results(
    config, issue
):
    datasets = collect(PublicTransport(issue))["datasets"]
    (failed,) = [d for d in datasets if d.get("read_error")]
    assert failed["timeframe"] == "15m" and failed["candle_type"] == "futures"
    assert not failed["rows"] and "private detail" not in str(failed)
    assert sum(bool(d["rows"]) for d in datasets) == 7


@pytest.mark.parametrize("status", [418, 429])
def test_exchange_throttling_stops_queued_requests(config, status):
    transport = PublicTransport(status)
    datasets = collect(transport)["datasets"]
    assert 1 <= len(transport.windows) <= 4
    assert len(datasets) == 8 and all(d.get("read_error") for d in datasets)


def test_monitor_refuses_incomplete_universe_or_stale_exchange_clock(config):
    transport = PublicTransport()
    with pytest.raises(ValueError):
        collect(transport, local_time=NOW + 120_000)
    config.write_text("[strategy]\nuniverse_size=50\n")
    with pytest.raises(ValueError):
        collect(transport)
    assert not transport.windows


def test_disabled_market_data_prevents_public_reads(config):
    config.write_text("[market_data]\nenabled=false\n")
    with pytest.raises(ValueError, match="disabled"):
        collect(PublicTransport("disabled"))


def test_public_reader_respects_project_disable_switch_from_other_directories(
    tmp_path, monkeypatch
):
    from tools import candle_integrity_public as public

    project = tmp_path / "project"
    project.mkdir()
    (project / "config.toml").write_text("[market_data]\nenabled=false\n")
    monkeypatch.delenv("QUANT_CONFIG_FILE", raising=False)
    monkeypatch.setattr(public, "PROJECT_ROOT", project, raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="disabled"):
        collect(PublicTransport("disabled"))


def test_midcycle_region_denial_is_visible_without_erasing_window_identity(config):
    class Restricted(PublicTransport):
        async def get(self, path, params=None):
            if path.endswith("klines"):
                self.windows.append((path, params))
                raise PublicDataUnavailable(451, "region_unavailable", path)
            return await super().get(path, params)

    source = Restricted()
    snapshot = collect(source)
    assert snapshot["source_error"]["http_status"] == 451
    assert snapshot["source_error"]["endpoint"] == "/fapi/v1/klines"
    assert len(source.windows) == 1
    assert len(snapshot["datasets"]) == 8
    assert all(d["read_error"] == "region_unavailable" for d in snapshot["datasets"])


def test_watcher_recovers_full_default_window_after_451_without_restart(
    config, tmp_path, monkeypatch, capsys
):
    from tools import check_candle_integrity as check

    config.write_text("")  # 使用默认 50 个合约和 48 根已收盘 K 线，隔离本机配置。
    monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(BinanceUsdMSource, "_now_ms", lambda self: NOW)
    fixture = PublicTransport(symbols=[f"ASSET{i}USDT" for i in range(50)], bars=48)
    calls = []

    class Session:
        @asynccontextmanager
        async def get(self, path, *, params, allow_redirects):
            calls.append(path)
            if len(calls) == 1:
                yield SimpleNamespace(status=451)
            else:
                yield SimpleNamespace(status=200, json=lambda: fixture.get(path, params))

        async def close(self):
            pass

    monkeypatch.setattr("aiohttp.ClientSession", lambda **kwargs: Session())
    status = tmp_path / "status.json"
    report = tmp_path / "report.json"
    result = check.main([
        "--watch", "--binance-public", "--interval", "0.01", "--max-cycles", "2",
        "--status-document", str(status), "--output", str(report),
    ])
    blocked, recovered = map(json.loads, capsys.readouterr().out.splitlines())
    assert calls[:2] == ["/fapi/v1/time", "/fapi/v1/time"]
    assert blocked["pid"] == recovered["pid"] and [blocked["cycles"], recovered["cycles"]] == [1, 2]
    assert not blocked["ok"] and blocked["source_error"]["http_status"] == 451
    assert blocked["exchange_time_ms"] is None and blocked["last_success_at_utc"] is None
    assert blocked["dataset_count"] == blocked["row_count"] == 0
    assert result == 0 and recovered["ok"] and recovered["exchange_time_ms"] == NOW
    assert recovered["last_error"] is None and "source_error" not in recovered
    assert recovered["successful_dataset_count"] == recovered["dataset_count"] == 400
    assert recovered["row_count"] == 19_200 and recovered["failed_dataset_count"] == 0
    assert recovered["missing_closed_rows"] == recovered["gap_count"] == 0
    assert recovered["duplicate_timestamp_count"] == 0
    published = json.loads(status.read_text())
    assert len({tuple(d["identity"]) for d in published["datasets"]}) == 400
    assert all(d["row_count"] == 48 and d["tail_passes"] for d in published["datasets"])
    full = json.loads(report.read_text())
    assert full["ok"] and full["generated_at_utc"] == recovered["last_success_at_utc"]


def test_short_public_window_counts_as_a_failed_series_and_keeps_observed_rows(config):
    from tools.check_candle_integrity import inspect_snapshot

    report = inspect_snapshot(
        collect(PublicTransport("missing")), required_fields=("quote_volume", "num_trades"),
        max_age_bars=1, as_of_ms=NOW, formula_check=False,
    )
    assert not report["ok"] and report["dataset_count"] == 8
    failed, = [item for item in report["datasets"] if not item["ok"]]
    assert "window_coverage_missing" in failed["errors"]
    assert failed["row_count"] == 1
    assert failed["window_coverage"]["missing_closed_rows"] == 1
    assert report["failed_dataset_count"] == 1
    assert report["successful_dataset_count"] == 7
