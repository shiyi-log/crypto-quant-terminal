from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from tools import run_r11_forward_paper_t027 as runner

DAY_MS = 86_400_000


def _snapshot(timestamp: int, scheduled_decision_ts: int) -> dict:
    timestamp_iso = datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat()
    expiry_ts = scheduled_decision_ts + 30 * DAY_MS
    return {
        "event": "snapshot",
        "timestamp": timestamp,
        "timestamp_iso": timestamp_iso,
        "scheduled_decision_ts": scheduled_decision_ts,
        "schedule_status": "on_boundary",
        "asset": "BTC",
        "spot_index": 100_000.0,
        "selected_expiry_ts": expiry_ts,
        "selected_expiry_iso": datetime.fromtimestamp(expiry_ts / 1000, timezone.utc).isoformat(),
        "target_expiry_ts": expiry_ts,
        "strike": 100_000.0,
        "legs": {"call": {}, "put": {}},
        "paper_premium_bid_usd": 95.0,
        "paper_premium_ask_usd": 105.0,
        "paper_premium_mark_usd": 100.0,
        "paper_unit": {
            "executable_quantity_per_leg": 0.1,
            "actual_notional_usdt_per_leg": 1_250.0,
            "actual_straddle_notional_usdt": 2_500.0,
            "notional_residual_usdt_per_leg": 0.0,
        },
        "straddle_bid_ask_width_pct_of_bid": 1.0,
        "target_hedge_btc": 0.001,
        "perp": {"mark_price": 100_000.0},
    }


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_retry_within_same_utc_boundary_does_not_repeat_hedge_or_equity(tmp_path, monkeypatch):
    boundary = 1_800_000_000_000
    captured = iter((
        _snapshot(boundary + 200, boundary),
        _snapshot(boundary + 120_000, boundary),
    ))
    monkeypatch.setattr(runner, "fetch_snapshot", lambda now_ms=None, output=None: (next(captured), []))
    monkeypatch.setattr(runner, "transform_snapshot", lambda snapshot: snapshot)
    monkeypatch.setattr(runner, "sha256_file", lambda path: "test-sha256")

    output = tmp_path / "paper"
    runner.process(output, daily=True, record_entry=True)
    state_before_retry = json.loads((output / "equity_state.json").read_text())
    ledger_before_retry = _read_jsonl(output / "ledger_events.jsonl")

    runner.process(output, daily=True, record_entry=True)

    snapshots = _read_jsonl(output / "snapshots.jsonl")
    daily = _read_jsonl(output / "equity_daily.jsonl")
    ledger = _read_jsonl(output / "ledger_events.jsonl")
    state_after_retry = json.loads((output / "equity_state.json").read_text())

    assert [row["timestamp"] for row in snapshots] == [boundary + 200]
    assert [row["timestamp"] for row in daily] == [boundary + 200]
    assert len(ledger) == len(ledger_before_retry)
    assert state_after_retry == state_before_retry


def test_concurrent_runs_for_same_utc_boundary_write_one_observation(tmp_path, monkeypatch):
    boundary = 1_800_000_000_000
    captured = iter((
        _snapshot(boundary + 200, boundary),
        _snapshot(boundary + 120_000, boundary),
    ))
    counters_lock = threading.Lock()
    active_calls = 0
    maximum_active_calls = 0

    def fetch_snapshot(now_ms=None, output=None):
        nonlocal active_calls, maximum_active_calls
        with counters_lock:
            active_calls += 1
            maximum_active_calls = max(maximum_active_calls, active_calls)
        time.sleep(0.05)
        with counters_lock:
            active_calls -= 1
        return next(captured), []

    monkeypatch.setattr(runner, "fetch_snapshot", fetch_snapshot)
    monkeypatch.setattr(runner, "transform_snapshot", lambda snapshot: snapshot)
    monkeypatch.setattr(runner, "sha256_file", lambda path: "test-sha256")
    start = threading.Barrier(3)

    def run_boundary():
        start.wait()
        return runner.process(tmp_path / "paper", daily=True, record_entry=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_boundary)
        second = pool.submit(run_boundary)
        start.wait()
        first.result()
        second.result()

    output = tmp_path / "paper"
    snapshots = _read_jsonl(output / "snapshots.jsonl")
    daily = _read_jsonl(output / "equity_daily.jsonl")
    fills = [row for row in _read_jsonl(output / "ledger_events.jsonl") if row["event"] == "fill"]

    assert maximum_active_calls == 1
    assert len(snapshots) == 1
    assert len(daily) == 1
    assert len(fills) == 1
