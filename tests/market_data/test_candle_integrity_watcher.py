"""Exercise the CLI, its read-only monitor gate and the published watch status."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]


def snapshot(*times):
    return {
        "datasets": [
            {
                "exchange": "binance",
                "market": "futures",
                "pair": "BTC/USDT:USDT",
                "timeframe": "1m",
                "candle_type": "mark",
                "rows": [{"timestamp": t, "extras": {"closed": True}} for t in times],
            }
        ]
    }


@pytest.fixture
def check(tmp_path, monkeypatch):
    from tools import check_candle_integrity

    monkeypatch.setattr(check_candle_integrity, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("QUANT_DATABASE_URL", raising=False)
    return check_candle_integrity


def test_script_works_outside_project_without_legacy_pythonpath(tmp_path):
    # Run the entry point without consulting the operator's own gates or .env.
    scripts = tmp_path / "project/tools"
    scripts.mkdir(parents=True)
    for filename in ("check_candle_integrity.py", "candle_integrity_runtime.py"):
        shutil.copyfile(ROOT / "tools" / filename, scripts / filename)
    src = tmp_path / "snapshot.json"
    src.write_text(json.dumps(snapshot(0, 60000)))
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            sys.executable,
            str(scripts / "check_candle_integrity.py"),
            "--input",
            str(src),
            "--watch",
            "--interval",
            "0.01",
            "--max-cycles",
            "2",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    first, second = map(json.loads, result.stdout.splitlines())
    assert first["ok"] and second["ok"]
    assert [first["cycles"], second["cycles"]] == [1, 2]
    assert second["source"] == "offline_snapshot"
    assert second["dataset_count"] == 1


@pytest.mark.parametrize(
    "value", ["{", "[]", "false", '{"current_value":"false"}', '{"current_value":false}', "{}"]
)
def test_disabled_or_invalid_gate_blocks_audit_before_read(check, tmp_path, value):
    gates = tmp_path / "auth/gates.json"
    gates.parent.mkdir()
    content = '{"integrity.monitor_enabled":' + value + "}"
    gates.write_text(content)
    with pytest.raises(RuntimeError, match="integrity.monitor_enabled"):
        check.require_integrity_monitor_gate()
    assert gates.read_text() == content
    assert list(gates.parent.iterdir()) == [gates]


def test_watch_reloads_gate_and_recovers_without_restarting(check, tmp_path, monkeypatch, capsys):
    gates = tmp_path / "auth/gates.json"
    gates.parent.mkdir()
    src = tmp_path / "snapshot.json"
    src.write_text(json.dumps(snapshot(0, 60000)))
    real_audit = check.audit_once
    switches = [True, False, True]

    def change_gate(*args, **kwargs):
        gates.write_text(
            json.dumps({"integrity.monitor_enabled": {"current_value": switches.pop(0)}})
        )
        return real_audit(*args, **kwargs)

    monkeypatch.setattr(check, "audit_once", change_gate)
    code = check.main(["--watch", "--input", str(src), "--interval", "0.01", "--max-cycles", "3"])
    first, blocked, recovered = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["ok"] and recovered["ok"] and code == 0
    assert not blocked["ok"] and blocked["dataset_count"] == 0
    assert blocked["last_error"] == "IntegrityGateError"
    assert blocked["last_success_at_utc"] == first["last_success_at_utc"]
    assert recovered["cycles"] == 3 and recovered["last_error"] is None


@pytest.mark.parametrize(
    "payload,problem",
    [
        ({"datasets": []}, "empty_snapshot"),
        (snapshot(), "empty_dataset"),
        (snapshot(0, 120000), "timestamp_gaps"),
    ],
)
def test_bounded_watch_exposes_incomplete_final_cycle(check, tmp_path, payload, problem):
    src = tmp_path / "snapshot.json"
    src.write_text(json.dumps(payload))
    path = tmp_path / "report.json"
    assert (
        check.main(["--input", str(src), "--watch", "--max-cycles", "1", "--output", str(path)])
        == 1
    )
    report = json.loads(path.read_text())
    assert not report["ok"]
    errors = report["datasets"][0]["errors"] if report["datasets"] else report["errors"]
    assert problem in errors


def test_database_setting_is_scoped_and_connection_failure_is_redacted(
    check, tmp_path, monkeypatch, capsys
):
    (tmp_path / ".env").write_text("QUANT_DATABASE_URL='file-value'\nUNRELATED_KEY=ignored\n")
    assert check.database_url() == "file-value"
    assert "UNRELATED_KEY" not in os.environ
    monkeypatch.setenv("QUANT_DATABASE_URL", "explicit-value")
    assert check.database_url() == "explicit-value"

    def unavailable(**kwargs):
        raise ConnectionError("private database address")

    monkeypatch.setattr(check, "read_database_snapshot", unavailable)
    assert check.main(["--watch", "--max-cycles", "1"]) == 1
    stdout = capsys.readouterr().out
    assert "private database" not in stdout and "explicit-value" not in stdout
    status = json.loads(stdout)
    assert status["source"] == "postgresql"
    assert not status["ok"] and status["last_error"] == "ConnectionError"


def test_public_watch_uses_exchange_clock_and_never_falls_back_to_database(
    check, tmp_path, monkeypatch, capsys
):
    from tools import candle_integrity_public

    samples = [TimeoutError("secret"), snapshot(0, 60000)]

    async def read_public(*, window_bars):
        sample = samples.pop(0)
        if isinstance(sample, Exception):
            raise sample
        return dict(sample, snapshot_scope="binance_usdm_public", exchange_time_ms=125000)

    def forbid_db():
        pytest.fail("public watch accessed database configuration")

    monkeypatch.setattr(candle_integrity_public, "read_public_snapshot", read_public)
    monkeypatch.setattr(check, "database_url", forbid_db)
    status, report = tmp_path / "status.json", tmp_path / "report.json"
    status.write_text('{"source":"postgresql","last_success_at_utc":"unrelated"}')
    result = check.main(
        [
            "--watch",
            "--binance-public",
            "--max-cycles",
            "2",
            "--interval",
            "0.01",
            "--status-document",
            str(status),
            "--output",
            str(report),
        ]
    )
    assert result == 0
    out = capsys.readouterr().out
    assert "secret" not in out
    failed, current = map(json.loads, out.splitlines())
    assert failed["source"] == "binance_usdm_public" and not failed["ok"]
    assert failed["last_error"] == "TimeoutError" and failed["last_success_at_utc"] is None
    assert current["ok"] and current["row_count"] == 2
    last, full = json.loads(status.read_text()), json.loads(report.read_text())
    assert current["source"] == last["source"] == full["source"] == "binance_usdm_public"
    assert last["exchange_time_ms"] == full["policy"]["as_of_ms"] == 125000
    assert last["last_success_at_utc"] == full["last_success_at_utc"] == full["generated_at_utc"]
    assert full["datasets"][0]["tail"]["passes"]


@pytest.mark.parametrize("option", ["--persist", "--rest", "--full-history"])
def test_public_mode_rejects_incompatible_actions(check, option):
    assert check.main(["--binance-public", option]) == 1


def test_second_scheduler_refused_and_lock_released_after_exit(check, tmp_path):
    first = check.public_watch_lock()
    with first:
        with pytest.raises(BlockingIOError):
            with check.public_watch_lock():
                pytest.fail("duplicate public scheduler was allowed")
    with check.public_watch_lock():
        assert not (tmp_path / "auth/gates.json").exists()


def test_status_does_not_claim_success_when_report_cannot_be_published(check, tmp_path):
    src = tmp_path / "source.json"
    src.write_text(json.dumps(snapshot(0, 60000)))
    status = tmp_path / "status.json"
    status.write_text('{"source":"offline_snapshot","last_success_at_utc":"previous"}')
    assert (
        check.main(
            [
                "--input",
                str(src),
                "--watch",
                "--max-cycles",
                "1",
                "--output",
                str(tmp_path),
                "--status-document",
                str(status),
            ]
        )
        == 1
    )
    published = json.loads(status.read_text())
    assert published["ok"] is False
    assert published["last_error"] == "report_publication_failed"
    assert published["last_success_at_utc"] == "previous"


def test_region_failure_retains_success_and_publishes_safe_diagnostics_then_recovers(
    check, tmp_path, monkeypatch, capsys
):
    from packages.market_data.binance import PublicDataUnavailable
    from tools import candle_integrity_public

    report = tmp_path / "report.json"
    status = tmp_path / "status.json"
    previous = "2026-12-19T19:22:50+00:00"
    status.write_text(json.dumps({"source": "binance_usdm_public", "last_success_at_utc": previous}))

    async def restricted(*, window_bars):
        raise PublicDataUnavailable(451, "region_unavailable", "/fapi/v1/time?detail=private")

    monkeypatch.setattr(candle_integrity_public, "read_public_snapshot", restricted)
    args = ["--binance-public", "--output", str(report)]
    watch = [*args, "--watch", "--max-cycles", "1", "--status-document", str(status)]
    assert check.main(watch) == 1
    for text in (report.read_text(), status.read_text(), capsys.readouterr().out):
        assert "private" not in text
        item = json.loads(text)
        assert not item["ok"] and item["last_success_at_utc"] == previous
        assert item["last_error"] == "region_unavailable"
        assert item["source_error"] == {"code": "region_unavailable", "http_status": 451,
                                        "endpoint": "/fapi/v1/time", "attempts": 1}
        assert item["dataset_count"] == 0
    assert check.main(args) == 1
    assert json.loads(capsys.readouterr().out)["source_error"]["http_status"] == 451
    assert json.loads(report.read_text())["last_error"] == "region_unavailable"

    async def healthy(*, window_bars):
        return dict(snapshot(0, 60000), exchange_time_ms=125000, snapshot_scope="binance_usdm_public")

    monkeypatch.setattr(candle_integrity_public, "read_public_snapshot", healthy)
    assert check.main(watch) == 0
    recovered = json.loads(status.read_text())
    assert recovered["ok"] and recovered["last_success_at_utc"] != previous
    assert not recovered.get("source_error") and recovered["last_error"] is None


def test_status_write_failure_preserves_successful_report_time_on_next_failed_cycle(
    check, tmp_path, monkeypatch, capsys
):
    src = tmp_path / "source.json"
    src.write_text(json.dumps(snapshot(0, 60_000)))
    status = tmp_path / "status.json"
    report = tmp_path / "report.json"
    write = check._write_json
    successes = []

    def fail_first_status(path, payload):
        if path == status and not successes:
            published = json.loads(report.read_text())
            assert published["ok"]
            successes.append(published["generated_at_utc"])
            src.write_text(json.dumps(snapshot(0, 120_000)))
            raise OSError("status file is not writable")
        write(path, payload)

    monkeypatch.setattr(check, "_write_json", fail_first_status)
    assert check.main([
        "--watch", "--input", str(src), "--interval", "0.01", "--max-cycles", "2",
        "--output", str(report), "--status-document", str(status),
    ]) == 1
    first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["last_error"] == "status_publication_failed"
    assert not first["ok"] and not second["ok"]
    assert first["last_success_at_utc"] == second["last_success_at_utc"] == successes[0]
    for path in (status, report):
        assert json.loads(path.read_text())["last_success_at_utc"] == successes[0]
