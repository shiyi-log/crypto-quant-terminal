from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from tools import run_r11_forward_paper_t027 as runner
from tools import run_r11_forward_paper_t032 as dual
from tools import run_r11_conditional as dvol


from tools import r11_forward_watchdog as watchdog
from tools import run_r11_forward_paper as paper


@pytest.mark.parametrize(
    "relative_path",
    (
        "research_multi_strategy/R11_EXECUTABLE_SCALE_T026_20261025.md",
        "research_multi_strategy/R11_FORWARD_PAPER_EXECUTABLE_T027_20261025.md",
        "research_multi_strategy/R11_FORWARD_PAPER_CONDITIONAL_T032_20261025.md",
    ),
)
def test_forward_paper_requires_frozen_spec_file(relative_path: str) -> None:
    assert (paper.ROOT / relative_path).is_file()


def test_stale_quote_cache_is_refreshed(tmp_path: Path) -> None:
    cache = tmp_path / "ticker.json"
    cache.write_text(json.dumps({"result": {"timestamp": 1}}))
    old = time.time() - 3600
    os.utime(cache, (old, old))
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return json.dumps({"result": {"timestamp": 2}}).encode()

    requests: list[dict[str, object]] = []
    result = paper._download_json(
        "https://example.test/ticker",
        cache,
        requests,
        fetcher=fetch,
        cache_ttl_seconds=60,
    )

    assert result["result"]["timestamp"] == 2
    assert calls == ["https://example.test/ticker"]
    assert requests[-1]["cached"] is False
    assert requests[-1]["cache_age_seconds"] >= 3600


def test_old_exchange_quote_is_rejected_even_when_cache_file_is_new(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="stale quote"):
        paper.require_fresh_quote_timestamp(
            1_700_000_000_000,
            now_ms=1_700_000_900_000,
            max_age_ms=60_000,
            label="BTC-PERPETUAL",
        )


def test_watchdog_preserves_child_output_and_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "runner.log"
    command: list[str] = []

    def fake_run(args, **kwargs):
        command.extend(args)
        assert kwargs["stdout"] is not subprocess.DEVNULL
        assert kwargs["stderr"] is not subprocess.DEVNULL
        kwargs["stdout"].write("child stdout\n")
        kwargs["stderr"].write("child stderr\n")
        return subprocess.CompletedProcess(args, 7)

    monkeypatch.setattr(watchdog, "ROOT", tmp_path)
    monkeypatch.setattr(watchdog, "OUT", tmp_path / "artifacts")
    monkeypatch.setattr(watchdog, "RUNNER_LOG", log_path)
    monkeypatch.setattr(watchdog.subprocess, "run", fake_run)

    result = watchdog.run_forward_job()

    assert result == 7
    assert command[-1] == "--record-entry"
    assert "child stdout" in log_path.read_text()
    assert "child stderr" in log_path.read_text()


def test_watchdog_scheduler_lock_allows_only_one_owner(tmp_path: Path) -> None:
    with watchdog.scheduler_lock(tmp_path) as first:
        assert first is True
        with watchdog.scheduler_lock(tmp_path) as second:
            assert second is False
    with watchdog.scheduler_lock(tmp_path) as reacquired:
        assert reacquired is True


DAY = paper.DAY_MS
START = 21000 * DAY


def quotes(at, *, bad_name=None, shift=0, strike=100000):
    def fetch(url):
        if "get_index_price" in url:
            result = {"index_price": 100000}
        elif "get_instruments" in url:
            result = [
                {"state": "open", "option_type": leg, "strike": strike,
                 "expiration_timestamp": START + DAY * 30,
                 "instrument_name": name, "contract_size": 1, "min_trade_amount": 0.1}
                for leg, name in (("call", "BTC-C"), ("put", "BTC-P"))
            ]
        else:
            name = url.split("=")[-1]
            result = {"timestamp": at + (shift if name == bad_name else 0),
                      "instrument_name": name, "mark_price": 100000 if name == "BTC-PERPETUAL" else .025,
                      "best_bid_price": .02, "best_ask_price": .03, "mark_iv": 50, "best_bid_amount":1,"best_ask_amount":1,
                      "greeks": {"delta": .5 if name=="BTC-C" else -.4}}
        return json.dumps({"result": result}).encode()
    return fetch


@pytest.mark.parametrize("name", ["BTC-C", "BTC-P", "BTC-PERPETUAL"])
@pytest.mark.parametrize("shift", [-DAY, DAY])
def test_snapshot_rejects_bad_exchange_time(tmp_path, name, shift):
    with pytest.raises(RuntimeError, match="quote"):
        paper.fetch_snapshot(START, output=tmp_path, fetcher=quotes(START,bad_name=name,shift=shift))


def test_held_position_rejects_stale_mark(tmp_path):
    with pytest.raises(RuntimeError, match="quote"):
        runner.fetch_expiry_premiums(START + 30*DAY, 100000, START, tmp_path, 100000,
                                     fetcher=quotes(START - DAY))


def test_bad_response_does_not_poison_cache(tmp_path):
    path = tmp_path / "market.json"
    with pytest.raises(RuntimeError):
        paper._download_json("test", path, [], lambda url:b'{"error":"failure"}')
    assert not path.exists()


def test_duplicate_day_uses_one_validated_market_snapshot(tmp_path, monkeypatch):
    reads = []
    def fetch(now_ms, *, output):
        reads.append(now_ms)
        return paper.fetch_snapshot(now_ms, output=output, fetcher=quotes(now_ms))
    monkeypatch.setattr(runner, "fetch_snapshot", fetch)
    monkeypatch.setattr(dvol, "live_entry_gate", lambda *args: {"decision":"enter"})
    first = dual.run(tmp_path,now_ms=START+1000,daily=True,record_entry=True)
    dual.run(tmp_path,now_ms=START+5000,daily=True,record_entry=True)
    assert reads == [START+1000]
    for prefix in ("conditional_", "unconditional_"):
        assert len(dual.read_jsonl(tmp_path / (prefix+"equity_daily.jsonl"))) == 1
        assert first[prefix[:-1]+"_report"]["snapshot"]["timestamp"] == START+1000


def test_missing_spec_prevents_any_write(tmp_path, monkeypatch):
    monkeypatch.setattr(dual, "SPEC_PATH", tmp_path / "missing.md")
    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms,output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=quotes(now_ms)))
    monkeypatch.setattr(dvol, "live_entry_gate", lambda *args: {"decision":"enter"})
    with pytest.raises(FileNotFoundError):
        dual.run(tmp_path,now_ms=START,daily=True,record_entry=True)
    assert not list(tmp_path.glob("*.json*"))


def test_failed_second_track_leaves_both_unchanged(tmp_path,monkeypatch):
    original = dual.process
    def process(out, **kwargs):
        if kwargs["file_prefix"] == "unconditional_":
            raise RuntimeError("interrupted")
        return original(out, **kwargs)
    monkeypatch.setattr(dual, "process", process)
    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms,output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=quotes(now_ms)))
    monkeypatch.setattr(dvol, "live_entry_gate", lambda *args: {"decision":"enter"})
    with pytest.raises(RuntimeError,match="interrupted"):
        dual.run(tmp_path,now_ms=START,daily=True,record_entry=True)
    assert not list(tmp_path.glob("*.json*"))


def test_recovery_restores_open_position_valuation(tmp_path):
    path=tmp_path/"ledger.jsonl"
    runner.write_jsonl(path, [
        {"event":"fill","timestamp":START,"position_id":"id","strike":60000,
         "expiry_ts":START+DAY*30,"paper_premium_bid_usd":100},
        {"event":"mark","timestamp":START+DAY,"position_id":"id","mark_premium_usd":80},
        {"event":"hedge","timestamp":START+DAY,"position_id":"id","fee_usd":1},
    ])
    state=runner.rebuild_state_from_ledger(path)
    assert state["last_timestamp"]==START+DAY
    assert state["last_equity"]==50019
    assert state["positions"]["id"]["strike"]==60000


def test_watchdog_uses_utc_midnight_regardless_of_machine_timezone():
    from datetime import datetime
    now=datetime.fromisoformat("2026-12-18T18:59:00-05:00")
    assert watchdog.next_run(now)==datetime.fromisoformat("2026-12-19T00:00:00+00:00")


def fake_market(monkeypatch):
    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms,output: paper.fetch_snapshot(
        now_ms, output=output, fetcher=quotes(now_ms)))
    monkeypatch.setattr(dvol, "live_entry_gate", lambda *args: {"decision":"enter"})


def test_off_window_daily_does_not_mutate_accounting_or_claim_success(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    result = dual.run(tmp_path,now_ms=START+3_600_000,daily=True,record_entry=True)
    assert result["run_mode"]=="skipped_outside_boundary"
    assert not list(tmp_path.glob("*.json*"))


def test_recover_interrupted_publish_before_retry(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    replace = os.replace
    def fail_mid_publish(source, dest):
        if Path(dest) == tmp_path / "unconditional_ledger_events.jsonl":
            raise OSError("interrupted publish")
        return replace(source, dest)
    with monkeypatch.context() as block:
        block.setattr(os, "replace", fail_mid_publish)
        with pytest.raises(OSError, match="interrupted publish"):
            dual.run(tmp_path,now_ms=START+100,daily=True,record_entry=True)
    dual.run(tmp_path,now_ms=START+200,daily=True,record_entry=True)
    for prefix in ("conditional_", "unconditional_"):
        events=dual.read_jsonl(tmp_path/(prefix+"ledger_events.jsonl"))
        assert [e["timestamp"] for e in events if e["event"]=="fill"]==[START+100]


def test_dry_run_keeps_dvol_and_every_live_file_intact(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    dual.run(tmp_path,now_ms=START+100,daily=True,record_entry=True)
    def gate(ts,out):
        (out/"conditional_dvol_history.jsonl").write_text("changed")
        return {"decision":"enter"}
    monkeypatch.setattr(dvol,"live_entry_gate",gate)
    before={p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    dual.run(tmp_path,now_ms=START+DAY+100,dry_run_lifecycle=True,record_entry=True)
    assert all(p.read_bytes()==content for p,content in before.items())


def test_position_mark_uses_actual_strike_and_executable_size(tmp_path):
    mark,ask=runner.fetch_expiry_premiums(START+30*DAY,100000,START,tmp_path,100000,
                                          fetcher=quotes(START))
    assert mark==500 and ask==600


def test_dual_rejects_non_daily_writes_and_legacy_books(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    with pytest.raises(ValueError, match="daily"):
        dual.run(tmp_path, now_ms=START, record_entry=True)
    (tmp_path / "conditional_equity_daily.jsonl").write_text("{}\n")
    with pytest.raises(RuntimeError, match="unverified"):
        dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)


def test_repeated_dry_run_reuses_existing_evidence(tmp_path,monkeypatch):
    fake_market(monkeypatch)
    dual.run(tmp_path,now_ms=START+100,dry_run_lifecycle=True)
    before = {p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    dual.run(tmp_path,now_ms=START+500,dry_run_lifecycle=True)
    assert before == {p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_archive_and_audit_detect_damage_without_rewriting_history(tmp_path,monkeypatch):
    from tools.audit_r11 import audit
    fake_market(monkeypatch)
    for ts in [START,START+DAY]:
        dual.run(tmp_path, now_ms=ts, daily=True, record_entry=True)
    assert audit(tmp_path)["passed"]
    manifest = json.loads((tmp_path/"manifest.json").read_text())
    assert sum("ticker_BTC-PERPETUAL" in name for name in manifest["files"]) == 2
    path = tmp_path / "quotes" / str(START) / "ticker_BTC-PERPETUAL.json"
    path.write_text("{}")
    assert not audit(tmp_path)["passed"]
    with pytest.raises(RuntimeError, match="unverified"):
        dual.run(tmp_path, now_ms=START+2*DAY,daily=True,record_entry=True)
    assert path.read_text()=="{}"


def test_gate_excludes_unavailable_current_and_uses_incremental_window(tmp_path, monkeypatch):
    runner.write_jsonl(tmp_path/"conditional_dvol_history.jsonl",
                       [{"timestamp":START-i*DAY,"iv":40} for i in range(253)])
    calls = []
    def missing(start, end, **kwargs):
        calls.append((start,end))
        raise TimeoutError()
    monkeypatch.setattr(dvol,"_fetch_dvol_hourly",missing)
    monkeypatch.setattr(dvol.time,"sleep",lambda *a: None)
    gate = dvol.live_entry_gate(START,tmp_path)
    assert gate["decision"]=="unknown"
    assert gate["entry_dvol_1h"] is None
    assert all(START-DAY <= start <= end == START for start,end in calls)


def test_held_option_does_not_require_bid_for_a_buyback(tmp_path):
    def one_sided(url):
        data=json.loads(quotes(START)(url))
        if "ticker" in url:
            data["result"]["best_bid_price"]=None
        return json.dumps(data).encode()
    assert runner.fetch_expiry_premiums(START+30*DAY,100000,START,tmp_path,100000,
                                      fetcher=one_sided)==(500,600)


def test_t032_closes_at_last_boundary_with_executable_ask(tmp_path,monkeypatch):
    fake_market(monkeypatch)
    dual.run(tmp_path,now_ms=START,daily=True,record_entry=True)
    dual.run(tmp_path,now_ms=START+29*DAY,daily=True,record_entry=True)
    events=dual.read_jsonl(tmp_path/"conditional_ledger_events.jsonl")
    assert [e["exit_premium_usd"] for e in events if e["event"]=="exit"]==[600]
    assert runner.rebuild_state_from_ledger(tmp_path/"conditional_ledger_events.jsonl")==json.loads(
        (tmp_path/"conditional_equity_state.json").read_text())


def test_does_not_simulate_fill_above_visible_size(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    def fetch(now_ms, output):
        snap,req=paper.fetch_snapshot(now_ms,output=output,fetcher=quotes(now_ms))
        snap["legs"]["put"]["best_bid_amount"]=0.01
        return snap,req
    monkeypatch.setattr(runner,"fetch_snapshot",fetch)
    with pytest.raises(RuntimeError,match="depth"):
        dual.run(tmp_path,now_ms=START,daily=True,record_entry=True)
    assert not list(tmp_path.glob("*ledger*"))


def test_dry_run_recovers_its_own_interrupted_publish(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    live = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    original = os.replace

    def interrupt(source, target):
        if Path(target) == tmp_path / "unconditional_dryrun_ledger_events.jsonl":
            raise OSError("interrupted dry run")
        return original(source, target)

    with monkeypatch.context() as block:
        block.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted dry run"):
            dual.run(tmp_path, now_ms=START + DAY, dry_run_lifecycle=True)
    assert (tmp_path / ".pending").is_dir()
    assert (tmp_path / "conditional_dryrun_ledger_events.jsonl").is_file()

    dual.run(tmp_path, now_ms=START + DAY + 100, dry_run_lifecycle=True)
    assert not (tmp_path / ".pending").exists()
    for prefix in ("conditional_", "unconditional_"):
        events = dual.read_jsonl(tmp_path / (prefix + "dryrun_ledger_events.jsonl"))
        assert [event["timestamp"] for event in events if event["event"] == "fill"] == [START + DAY]
    recovered = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    dual.run(tmp_path, now_ms=START + DAY + 200, dry_run_lifecycle=True)
    assert recovered == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert all(p.read_bytes() == content for p, content in live.items())
    assert dual.audit(tmp_path)["passed"]


def test_dry_run_cannot_recover_pending_daily_publish(tmp_path, monkeypatch):
    fake_market(monkeypatch)
    original = os.replace

    def interrupt(source, target):
        if Path(target) == tmp_path / "unconditional_ledger_events.jsonl":
            raise OSError("interrupted publish")
        return original(source, target)

    with monkeypatch.context() as block:
        block.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted publish"):
            dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(RuntimeError, match="pending"):
        dual.run(tmp_path, now_ms=START, dry_run_lifecycle=True)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    dual.run(tmp_path, now_ms=START+100, daily=True, record_entry=True)
    assert dual.audit(tmp_path)["passed"]


def test_same_endpoint_refresh_preserves_both_responses_and_audit(tmp_path, monkeypatch):
    fake_market(monkeypatch)

    def refresh(now_ms, output):
        snapshot, requests = paper.fetch_snapshot(now_ms, output=output, fetcher=quotes(now_ms))
        cache = output / "raw_cache" / "instruments_btc_option.json"
        paper._download_json(requests[1]["url"], cache, requests,
                             lambda _: b'{"result":[]}', cache_ttl_seconds=0)
        return snapshot, requests

    monkeypatch.setattr(runner, "fetch_snapshot", refresh)
    dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    rows = dual.read_jsonl(tmp_path / "conditional_api_requests.jsonl")
    instruments = [row for row in rows if "get_instruments" in row["url"]]
    assert len({r["sha256"] for r in instruments}) == 2
    assert dual.audit(tmp_path)["passed"]
    fake_market(monkeypatch)
    dual.run(tmp_path, now_ms=START+DAY, daily=True, record_entry=True)
    assert dual.audit(tmp_path)["passed"]


def test_new_quote_evidence_is_verified_before_publish(tmp_path, monkeypatch):
    fake_market(monkeypatch)

    def corrupt(now_ms, output):
        snapshot, requests = paper.fetch_snapshot(now_ms, output=output, fetcher=quotes(now_ms))
        (output / "raw_cache" / "index_price.json").write_text("{}")
        return snapshot, requests

    monkeypatch.setattr(runner, "fetch_snapshot", corrupt)
    with pytest.raises(RuntimeError, match="quote evidence"):
        dual.run(tmp_path, now_ms=START, daily=True, record_entry=True)
    assert not (tmp_path / "REPORT.json").exists()
