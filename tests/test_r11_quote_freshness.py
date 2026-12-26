import json

import pytest

from tools import run_r11_forward_paper as paper
from tools import run_r11_forward_paper_t027 as runner
from tools import run_r11_forward_paper_t032 as dual
from test_r11_operational_reliability import DAY, START, fake_market, quotes


def _files(path):
    return {p: p.read_bytes() for p in path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("timestamp", [str(START + DAY), START + DAY + .5, True, 0, None])
def test_bad_perpetual_timestamp_preserves_both_books(tmp_path, monkeypatch, timestamp):
    fake_market(monkeypatch)
    dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    before = _files(tmp_path)

    def fetch(url):
        data = json.loads(quotes(START + DAY)(url))
        if "BTC-PERPETUAL" in url:
            data["result"]["timestamp"] = timestamp
        return json.dumps(data).encode()

    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms, output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=fetch))
    with pytest.raises(RuntimeError, match="quote timestamp"):
        dual.run(tmp_path, now_ms=START + DAY, daily=True, record_entry=True)
    assert _files(tmp_path) == before


@pytest.mark.parametrize("delay_ms,held_age", [(90_000, 0), (5_000, 56_000), (5_000, 55_000)])
def test_held_market_delay_rechecks_all_quotes_before_publish(tmp_path, monkeypatch, delay_ms, held_age):
    fake_market(monkeypatch)
    dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    before = _files(tmp_path)
    now = START + DAY + 10_000
    monkeypatch.setattr(dual.time, "time", lambda: now / 1000)

    def fetch(url):
        nonlocal now
        data = json.loads(quotes(now)(url))
        if "get_instruments" in url:
            data["result"] += [dict(i, expiration_timestamp=START + 31 * DAY,
                                    instrument_name=i["instrument_name"] + "-NEW") for i in data["result"]]
        elif "-NEW" in url:
            data["result"]["instrument_name"] = url.split("=")[-1]
        elif "ticker" in url and "BTC-PERPETUAL" not in url:
            if "BTC-P" in url:
                now += delay_ms
            data["result"]["timestamp"] = now - held_age
        return json.dumps(data).encode()

    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms, output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=fetch))
    original = runner.fetch_expiry_premiums
    monkeypatch.setattr(runner, "fetch_expiry_premiums",
                        lambda *args, **kwargs: original(*args, fetcher=fetch, **kwargs))
    if delay_ms + held_age > paper.MAX_QUOTE_AGE_MS:
        with pytest.raises(RuntimeError, match="stale quote"):
            dual.run(tmp_path, daily=True, record_entry=True)
        assert _files(tmp_path) == before
    else:
        dual.run(tmp_path, daily=True, record_entry=True)
        assert dual.audit(tmp_path)["passed"]
        manifest = json.loads((tmp_path / "manifest.json").read_text())
        record = manifest["quote_checks"][str(START + DAY + 10_000)]
        assert record["checked_ms"] == now
        assert len(record["timestamps"]) == 5
        record["checked_ms"] += 1
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        assert not dual.audit(tmp_path)["passed"]
    assert now == START + DAY + 10_000 + delay_ms


def test_slow_staging_with_frozen_wall_time_aborts_before_publication(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    monkeypatch.setattr(dual.time, "time", lambda: START / 1000)
    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms, output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=quotes(START)))
    ticks = iter([0, (paper.MAX_QUOTE_AGE_MS + 1) * 1_000_000])
    monkeypatch.setattr(dual.time, "monotonic_ns", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="stale quote"):
        dual.run(tmp_path, daily=True, record_entry=True)
    assert not list(tmp_path.glob("*.json*"))
