import asyncio
import io
import json
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest

from packages.market_data.models import Candle
from tools import recover_postgres_history as recovery
from tools.recover_postgres_history import (
    SOURCE_KEY,
    USER_MINUTE_START_MS,
    _derived_extras,
    build_manifest,
    candle_row,
    missing_ranges,
)


@pytest.fixture
def manifest_source(tmp_path, monkeypatch):
    # 使用独立的合成清单，避免测试访问外接磁盘或真实行情证据。
    identities, datasets = [], []
    for interval, kind, count in [
        ("1d", "futures", 19), ("1d", "orderflow", 2),
        ("1h", "futures", 17), ("1h", "mark", 20),
        ("5m", "futures", 17), ("5m", "orderflow", 17),
        ("1m", "futures", 17), ("1m", "orderflow", 17),
    ]:
        for index in range(count):
            key = ["binance", "futures", f"TEST{index}/USDT:USDT", interval, kind]
            identities.append(key)
            if interval == "1m":
                continue
            gaps = [{"missing_bars": 64_444}] if not datasets else []
            datasets.append({
                **dict(zip(recovery.RECOVERY_IDENTITIES, key, strict=True)),
                "first_timestamp": 0, "row_count": 2,
                "last_timestamp": (64_445 if gaps else 1) * recovery.INTERVAL_MS[interval],
                "gap_count": len(gaps), "gaps": gaps,
            })
    (tmp_path / "reconciliation.json").write_text(json.dumps({
        "old_series_absent_from_rebuild": identities,
    }))
    report = tmp_path / "candle_integrity_report.json"
    report.write_text(json.dumps({"generated_at_utc": "2026-11-23T00:00:00Z", "datasets": datasets}))
    monkeypatch.setattr(recovery, "SOURCE", tmp_path)
    return report


def test_recovery_manifest_has_pinned_126_identities_and_user_minute_origin(manifest_source):
    manifest = build_manifest()
    assert len(manifest["series"]) == 126
    minute_rows = [row for row in manifest["series"] if row["identity"][3] == "1m"]
    assert len(minute_rows) == 34
    assert {row["origin_ms"] for row in minute_rows} == {USER_MINUTE_START_MS}
    assert {row["origin_basis"] for row in minute_rows} == {
        "user_confirmed_2026-12-11T00:00:00Z"
    }
    mirrors = [row for row in manifest["series"] if row["identity"][4] == "orderflow"]
    assert len(mirrors) == 36
    assert all(row["derive_from"][-1] == "futures" for row in mirrors)
    assert sum(row["historical_missing_slots"] or 0 for row in manifest["series"]) == 64_444


def test_manifest_rejects_changed_gap_count(manifest_source):
    report = json.loads(manifest_source.read_text())
    report["datasets"][0]["gaps"][0]["missing_bars"] -= 1
    manifest_source.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="historical gap total"):
        build_manifest()


def test_pre_recovery_dump_uses_verified_connection_user(tmp_path, monkeypatch):
    conn = Mock()
    conn.info.user = "isolated_owner"
    conn.execute.return_value.fetchone.return_value = {"count": 0}
    for key in ("BASELINE_PATH", "BASELINE_DUMP", "JOURNAL_PATH"):
        monkeypatch.setattr(recovery, key, tmp_path / key)
    monkeypatch.setattr(recovery, "_ensure_evidence_volume_mounted", lambda: None)
    monkeypatch.setattr(recovery, "_base_baseline", lambda _: {
        "candle_rows": 74_387, "dataset_rows": 35,
    })
    process = Mock(stdout=io.BytesIO(b"sample dump"), stderr=io.BytesIO())
    process.wait.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(recovery.subprocess, "Popen", popen)
    identity = ("binance", "futures", "TEST/USDT:USDT", "1m", "futures")

    recovery.ensure_recovery_baseline(conn, {"series": [{"identity": identity}]})

    command = popen.call_args.args[0]
    assert command[command.index("-U") + 1] == conn.info.user
    assert recovery.BASELINE_DUMP.read_bytes() == b"sample dump"


def test_local_recovery_target_requires_a_single_volume_and_pinned_id(tmp_path, monkeypatch):
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"volume": "test-volume", "system_identifier": "123"}))
    root, identifier = recovery._local_target(target)
    assert root.as_posix() == "/Volumes/test-volume/quant-history-recovery-20261219"
    assert identifier == "123"
    for volume, identifier in [("../data", "123"), ("..", "123"), ("test", "0"), ("test", "x")]:
        target.write_text(json.dumps({"volume": volume, "system_identifier": identifier}))
        with pytest.raises(ValueError):
            recovery._local_target(target)
    monkeypatch.setattr(recovery, "SYSTEM_ID", "")
    with pytest.raises(SystemExit) as exc:
        recovery.main(["--apply"])
    assert exc.value.code == 2


@pytest.mark.parametrize(("start", "end", "step", "present", "expected"), [
    (0, 8, 1, [0, 1, 4, 7], [(2, 4), (5, 7)]),
    (0, 12, 3, [0, 3, 9], [(6, 9)]),
    (6, 6, 3, [], []),
])
def test_missing_ranges_are_aligned_half_open_segments(start, end, step, present, expected):
    assert missing_ranges(start, end, step, present) == expected


def test_trade_recovery_row_preserves_official_fields_and_derives_flow():
    step = 60_000
    timestamp = 1_800_000_000_000
    candle = Candle(
        "BTCUSDT", "1m", timestamp, timestamp + step - 1,
        Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"),
        Decimal("10"), Decimal("1000"), 20, True, "trade",
        Decimal("6"), Decimal("650"),
    )
    row = candle_row(("binance", "futures", "BTC/USDT:USDT", "1m", "futures"), candle)
    assert row["source_key"] == SOURCE_KEY
    assert row["volume"] == 10
    assert row["extras"] == {
        "closed": True,
        "quote_volume": 1000,
        "num_trades": 20,
        "taker_buy_base": 6,
        "taker_buy_quote": 650,
        "flow_imbal_base": 0.2,
        "flow_imbal": 0.3,
        "flow_imbal_q": 0.3,
    }
    assert _derived_extras(candle) == row["extras"]


def _write_rollback_journal(tmp_path, monkeypatch, record):
    journal = tmp_path / "inserted-keys.jsonl"
    if record.get("type") == "metadata":
        record = {**record, "version": 1, "cluster_system_identifier": recovery.SYSTEM_ID,
                  "source_key": SOURCE_KEY}
    raw = (json.dumps(record, separators=(",", ":")) + "\n").encode()
    journal.write_bytes(raw)
    checksum = tmp_path / "recovery-artifacts.sha256"
    backup = [recovery.BASELINE_PATH, recovery.BASELINE_DUMP]
    paths = [path for path in backup if path.parent == tmp_path and path.is_file()] + [journal]
    checksum.write_text("".join(f"{recovery._sha256(path)}  {path.name}\n" for path in paths))
    monkeypatch.setattr(recovery, "JOURNAL_PATH", journal)
    monkeypatch.setattr(recovery, "CHECKSUM_PATH", checksum)


def test_rollback_journal_accepts_a_checksummed_key_inside_manifest_scope(tmp_path, monkeypatch):
    identity = ("binance", "futures", "BTC/USDT:USDT", "1m", "futures")
    timestamp = int(datetime.now(timezone.utc).timestamp() * 1000) // 60_000 * 60_000 - 60_000
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000}]}
    _write_rollback_journal(tmp_path, monkeypatch, {
        "type": "inserted", "identity": identity, "timestamp": timestamp,
        "source_key": SOURCE_KEY,
    })

    recovery._validate_rollback_journal(manifest)


def test_rollback_journal_rejects_a_checksummed_key_outside_manifest_scope(tmp_path, monkeypatch):
    identity = ("binance", "futures", "BTC/USDT:USDT", "1m", "futures")
    outside_identity = ("binance", "futures", "ETH/USDT:USDT", "1m", "futures")
    timestamp = int(datetime.now(timezone.utc).timestamp() * 1000) // 60_000 * 60_000 - 60_000
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000}]}
    _write_rollback_journal(tmp_path, monkeypatch, {
        "type": "inserted", "identity": outside_identity, "timestamp": timestamp,
        "source_key": SOURCE_KEY,
    })

    with pytest.raises(RuntimeError, match="approved scope"):
        recovery._validate_rollback_journal(manifest)


def test_rollback_journal_rejects_changes_after_last_checksum(tmp_path, monkeypatch):
    identity = ("binance", "futures", "BTC/USDT:USDT", "1m", "futures")
    timestamp = int(datetime.now(timezone.utc).timestamp() * 1000) // 60_000 * 60_000 - 60_000
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000}]}
    _write_rollback_journal(tmp_path, monkeypatch, {
        "type": "inserted", "identity": identity, "timestamp": timestamp,
        "source_key": SOURCE_KEY,
    })
    with recovery.JOURNAL_PATH.open("a", encoding="utf-8") as handle:
        handle.write("{}\n")

    with pytest.raises(RuntimeError, match="latest recorded checksum"):
        recovery._validate_rollback_journal(manifest)


def test_recovery_rejects_open_or_misaligned_candles():
    timestamp = 1_800_000_000_000
    candle = Candle(
        "BTCUSDT", "5m", timestamp, timestamp + 299_999,
        Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"),
        Decimal("10"), Decimal("1000"), 20, False, "trade",
        Decimal("6"), Decimal("650"),
    )
    with pytest.raises(ValueError, match="open candle"):
        candle_row(("binance", "futures", "BTC/USDT:USDT", "5m", "futures"), candle)
    wrong_symbol = Candle(
        "ETHUSDT", "1m", timestamp, timestamp + 59_999,
        Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"),
        Decimal("10"), Decimal("1000"), 20, True, "trade",
        Decimal("6"), Decimal("650"),
    )
    with pytest.raises(ValueError, match="identity"):
        candle_row(("binance", "futures", "BTC/USDT:USDT", "1m", "futures"), wrong_symbol)


@pytest.fixture
def isolated_recovery(tmp_path, monkeypatch):
    for key in ("BASELINE_PATH", "BASELINE_DUMP", "LOCK_PATH", "MANIFEST_PATH",
                "REPORT_PATH", "STATUS_PATH", "CHECKSUM_PATH", "JOURNAL_PATH"):
        monkeypatch.setattr(recovery, key, tmp_path / getattr(recovery, key).name)
    monkeypatch.setattr(recovery, "EVIDENCE", tmp_path)
    monkeypatch.setattr(recovery, "SYSTEM_ID", "123")
    monkeypatch.setattr(recovery, "_ensure_evidence_volume_mounted", lambda: None)
    monkeypatch.setattr(recovery, "load_or_create_manifest", lambda: {"series": []})
    conn = Mock()
    monkeypatch.setattr(recovery, "connect_recovery", lambda: conn)
    recovery.BASELINE_DUMP.write_bytes(b"sample dump")
    recovery.BASELINE_PATH.write_text(json.dumps({
        "cluster_system_identifier": recovery.SYSTEM_ID, "database": recovery.DATABASE,
        "dump_sha256": recovery._sha256(recovery.BASELINE_DUMP),
        "candle_rows": 3, "candle_sha256": "candles", "dataset_rows": 1, "dataset_sha256": "datasets",
    }))
    return conn


def test_verify_cannot_bless_changed_journal(tmp_path, monkeypatch, isolated_recovery):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    original = recovery.CHECKSUM_PATH.read_bytes()
    recovery.JOURNAL_PATH.write_bytes(b"")
    verify = Mock(return_value={"ok": True})
    monkeypatch.setattr(recovery, "verify_recovery", verify)

    assert recovery.main(["--verify", "--cutoff-ms", "60000"]) == 2
    verify.assert_not_called()
    assert recovery.CHECKSUM_PATH.read_bytes() == original
    assert recovery.main(["--rollback"]) == 2
    isolated_recovery.transaction.assert_not_called()
    assert recovery.CHECKSUM_PATH.read_bytes() == original


@pytest.mark.parametrize("args", [["--apply"], ["--watch", "--resume"]])
def test_failed_lock_preserves_running_recovery_status(args, isolated_recovery):
    recovery.STATUS_PATH.write_bytes(b'{"state":"healthy"}')
    recovery.CHECKSUM_PATH.write_bytes(b"recorded sums")
    with recovery._acquire_lock():
        assert recovery.main(args) == 2
    assert recovery.STATUS_PATH.read_bytes() == b'{"state":"healthy"}'
    assert recovery.CHECKSUM_PATH.read_bytes() == b"recorded sums"
    isolated_recovery.execute.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
def test_verify_keeps_validated_journal_digest(tmp_path, monkeypatch, isolated_recovery, changed):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    original = recovery.CHECKSUM_PATH.read_bytes()

    def verify(*args):
        if changed:
            recovery.JOURNAL_PATH.write_bytes(b"")
        return {"ok": True}

    monkeypatch.setattr(recovery, "verify_recovery", verify)
    result = recovery.main(["--verify", "--cutoff-ms", "60000"])
    assert result == (2 if changed else 0)
    if changed:
        assert not (recovery.EVIDENCE / "verification.json").exists()
        assert recovery.CHECKSUM_PATH.read_bytes() == original
    else:
        assert original in recovery.CHECKSUM_PATH.read_bytes()


@pytest.mark.parametrize("args", [
    ["--apply", "--resume"], ["--watch", "--resume"], ["--canary", "--resume"],
    ["--apply"],
])
@pytest.mark.parametrize("damage", ["truncated", "changed", "missing_checksums"])
def test_untrusted_journal_never_refreshes_recovery_evidence(
    args, damage, tmp_path, monkeypatch, isolated_recovery,
):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    recovery.STATUS_PATH.write_bytes(b'{"state":"healthy"}')
    original = recovery.CHECKSUM_PATH.read_bytes()
    if damage == "missing_checksums":
        recovery.CHECKSUM_PATH.unlink()
    else:
        recovery.JOURNAL_PATH.write_bytes(b"" if damage == "truncated" else b"{}\n")
    damaged = recovery.JOURNAL_PATH.read_bytes()
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))
    cycle = Mock(side_effect=RuntimeError("unexpected write"))
    monkeypatch.setattr(recovery, "run_cycle", cycle)
    monkeypatch.setattr(recovery, "run_canary", cycle)

    assert recovery.main(args) == 2
    cycle.assert_not_called()
    assert recovery.JOURNAL_PATH.read_bytes() == damaged
    assert recovery.STATUS_PATH.read_bytes() == b'{"state":"healthy"}'
    if damage == "missing_checksums":
        assert not recovery.CHECKSUM_PATH.exists()
    else:
        assert recovery.CHECKSUM_PATH.read_bytes() == original


@pytest.mark.parametrize("args", [["--apply", "--resume"], ["--watch", "--resume"]])
def test_resume_failure_before_open_preserves_evidence(args, tmp_path, monkeypatch, isolated_recovery):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    original = recovery.CHECKSUM_PATH.read_bytes()
    recovery.JOURNAL_PATH.write_bytes(b"")
    monkeypatch.setattr(recovery, "connect_recovery", Mock(side_effect=RuntimeError("unavailable")))
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))
    assert recovery.main(args) == 2
    assert recovery.CHECKSUM_PATH.read_bytes() == original
    assert not recovery.STATUS_PATH.exists()


@pytest.mark.parametrize("args", [["--apply", "--resume"], ["--watch", "--resume"]])
@pytest.mark.parametrize("changed", [False, True])
def test_interrupted_resume_only_records_own_appends(
    args, changed, tmp_path, monkeypatch, isolated_recovery,
):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    original = recovery.CHECKSUM_PATH.read_bytes()
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))

    async def interrupt(*, journal, **kwargs):
        journal.write({"type": "batch_started"}, durable=True)
        if changed:
            recovery.JOURNAL_PATH.write_bytes(b"")
        raise RuntimeError("interrupted")

    monkeypatch.setattr(recovery, "run_cycle", interrupt)
    assert recovery.main(args) == 2
    if changed:
        assert recovery.CHECKSUM_PATH.read_bytes() == original
    else:
        assert b"batch_started" in recovery.JOURNAL_PATH.read_bytes()
        recovery._validate_rollback_journal({"series": []})


@pytest.mark.parametrize("args", [["--apply", "--resume"], ["--watch", "--resume"]])
def test_resume_checks_its_journal_before_reporting_success(
    args, tmp_path, monkeypatch, isolated_recovery,
):
    _write_rollback_journal(tmp_path, monkeypatch, {"type": "metadata"})
    original = recovery.CHECKSUM_PATH.read_bytes()
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))

    async def complete(*, journal, **kwargs):
        journal.write({"type": "batch_committed"}, durable=True)
        return {"cutoff_by_interval_ms": {}}

    def verify(*args):
        recovery.JOURNAL_PATH.write_bytes(b"")
        return {
            "ok": True, "expected_rows": 1, "actual_rows": 1, "missing_rows": 0,
            "target_dataset_count": 1, "base_snapshot_unchanged": True, "failure_count": 0,
        }

    monkeypatch.setattr(recovery, "run_cycle", complete)
    monkeypatch.setattr(recovery, "verify_recovery", verify)
    assert recovery.main(args) == 2
    assert recovery.CHECKSUM_PATH.read_bytes() == original
    assert not (recovery.EVIDENCE / "verification.json").exists()
    assert not recovery.STATUS_PATH.exists()


def test_first_journal_and_clean_resume(tmp_path, isolated_recovery):
    manifest = {"series": []}
    journal = recovery.open_journal(resume=False, manifest=manifest)
    journal.close()
    recovery.write_recovery_checksums(verified_journal=journal.digest)
    assert json.loads(recovery.JOURNAL_PATH.read_text())["type"] == "metadata"
    resumed = recovery.open_journal(resume=True, manifest=manifest)
    resumed.write({"type": "canary_rolled_back"}, durable=True)
    resumed.close()
    recovery.write_recovery_checksums(verified_journal=resumed.digest)
    assert journal.digest != resumed.digest
    recovery._validate_rollback_journal(manifest)


def test_resume_rejects_missing_committed_database_row(tmp_path, isolated_recovery):
    identity = ("binance", "futures", "TEST/USDT:USDT", "1m", "futures")
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000}]}
    records = [
        {"type": "metadata", "version": 1, "cluster_system_identifier": recovery.SYSTEM_ID,
         "source_key": SOURCE_KEY},
        {"type": "batch_started", "batch_id": "batch-1", "identity": list(identity),
         "count": 1, "payload_sha256": "payload"},
        {"type": "inserted", "identity": list(identity), "timestamp": 60_000,
         "source_key": SOURCE_KEY},
        {"type": "commit_intent", "batch_id": "batch-1"},
        {"type": "batch_committed", "batch_id": "batch-1", "identity": list(identity), "count": 1},
    ]
    raw = b"".join((json.dumps(record, sort_keys=True) + "\n").encode() for record in records)
    recovery.JOURNAL_PATH.write_bytes(raw)
    digest = recovery._sha256(recovery.JOURNAL_PATH)
    conn = isolated_recovery
    result = Mock()
    result.fetchall.return_value = []
    conn.execute.return_value = result
    with pytest.raises(RuntimeError, match="committed recovery row is missing"):
        recovery._ensure_committed_rows_present(conn, manifest, digest)


def test_canary_compares_to_current_database_snapshot_with_existing_recovery_rows(
    tmp_path, isolated_recovery, monkeypatch,
):
    identity = ("binance", "futures", "AAVE/USDT:USDT", "1m", "futures")
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000,
                             "symbol": "AAVEUSDT"}]}
    before = {"candle_rows": 4, "candle_sha256": "rows", "dataset_rows": 1,
              "dataset_sha256": "datasets"}
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery, "_base_baseline", lambda _conn: before)
    monkeypatch.setattr(recovery, "_insert_rows", lambda *_args, **_kwargs: 1)
    recovery.BASELINE_PATH.write_text(json.dumps({**before, "candle_rows": 3}))

    class Transport:
        def __init__(self, **_kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            return None

    class Source:
        def __init__(self, _transport):
            pass
        async def server_time(self):
            return 1_000_000
        async def candles(self, *_args, **_kwargs):
            return [Candle("AAVEUSDT", "1m", 0, 59_999, Decimal("100"), Decimal("101"),
                            Decimal("99"), Decimal("100"), Decimal("1"), Decimal("100"),
                            1, True, "trade", Decimal("0.5"), Decimal("50"))]
        async def aclose(self):
            return None

    monkeypatch.setattr(recovery, "AiohttpPublicTransport", Transport)
    monkeypatch.setattr(recovery, "BinanceUsdMSource", Source)
    stored = {"timestamp": 0, "open": 100.0, "high": 101.0, "low": 99.0,
              "close": 100.0, "volume": 1.0,
              "extras": {"closed": True, "quote_volume": 100.0, "num_trades": 1,
                         "taker_buy_base": 0.5, "taker_buy_quote": 50.0,
                         "flow_imbal_base": 0.0, "flow_imbal": 0.0, "flow_imbal_q": 0.0},
              "source_key": SOURCE_KEY}
    conn = isolated_recovery
    result = Mock()
    result.fetchone.side_effect = [stored, {"count": 0}]
    conn.execute.return_value = result
    conn.transaction.return_value = nullcontext()
    journal = Mock()
    journal.digest = "journal"
    output = asyncio.run(recovery.run_canary(conn, journal, manifest))
    assert output["status"] == "canary_passed_and_rolled_back"


def test_database_error_during_cycle_is_reported_and_does_not_escape(
    isolated_recovery, monkeypatch,
):
    import psycopg

    monkeypatch.setattr(recovery, "load_or_create_manifest", lambda: {"series": []})
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery, "run_cycle", Mock(side_effect=psycopg.OperationalError("connection lost")))
    assert recovery.main(["--apply"]) == 2
    status = json.loads(recovery.STATUS_PATH.read_text())
    assert status["error"] == "OperationalError"


@pytest.fixture
def rollback_case(tmp_path, monkeypatch, isolated_recovery):
    identity = ("binance", "futures", "TEST/USDT:USDT", "1m", "futures")
    manifest = {"series": [{"identity": identity, "origin_ms": 0, "interval_ms": 60_000}]}
    _write_rollback_journal(tmp_path, monkeypatch, {
        "type": "inserted", "identity": identity, "timestamp": 60_000, "source_key": SOURCE_KEY,
    })
    baseline = json.loads(recovery.BASELINE_PATH.read_text())
    monkeypatch.setattr(recovery, "_base_baseline", lambda _: baseline)
    conn = isolated_recovery
    conn.transaction.return_value = nullcontext()
    copy = Mock()
    conn.cursor.return_value.copy.return_value = nullcontext(copy)
    conn.execute.return_value.fetchone.return_value = {"count": 0, "mismatch_count": 0, "missing_count": 1}
    conn.execute.return_value.rowcount = 0
    return conn, manifest, copy


def test_rollback_already_missing_key_preserves_baseline(rollback_case):
    conn, manifest, copy = rollback_case
    result = recovery.rollback_recovery(conn, manifest)
    copy.write_row.assert_called_once_with((*manifest["series"][0]["identity"], 60_000, SOURCE_KEY))
    assert result["base_snapshot_restored"]
    assert result["removed_rows"] == 0
    assert result["already_missing_rows"] == 1
    cleanup = next(call.args[0] for call in conn.execute.call_args_list
                   if "DELETE FROM quant.candle_datasets" in call.args[0])
    assert "rollback_keys" in cleanup and "NOT EXISTS" in cleanup


def test_missing_rollback_key_does_not_relax_baseline_check(rollback_case, monkeypatch):
    conn, manifest, _ = rollback_case
    saved = json.loads(recovery.BASELINE_PATH.read_text())
    monkeypatch.setattr(recovery, "_base_baseline", lambda _: {**saved, "dataset_sha256": "different"})
    with pytest.raises(RuntimeError, match="did not return to baseline"):
        recovery.rollback_recovery(conn, manifest)


def test_rollback_refuses_changed_source_before_deletion(rollback_case):
    conn, manifest, _ = rollback_case
    conn.execute.return_value.fetchone.side_effect = [{"mismatch_count": 1, "missing_count": 0}, {"count": 0}]
    with pytest.raises(RuntimeError, match="changed or unjournaled"):
        recovery.rollback_recovery(conn, manifest)
    assert not any("DELETE FROM" in call.args[0] for call in conn.execute.call_args_list)


def test_rollback_rejects_log_changed_between_check_and_copy(rollback_case):
    from contextlib import contextmanager

    conn, manifest, copy = rollback_case

    @contextmanager
    def change_log():
        old = recovery.JOURNAL_PATH.read_bytes()
        recovery.JOURNAL_PATH.write_bytes(old.replace(b'"timestamp":60000', b'"timestamp":120000'))
        yield copy
        recovery.JOURNAL_PATH.write_bytes(old)

    conn.cursor.return_value.copy.return_value = change_log()
    with pytest.raises(RuntimeError, match="rollback journal"):
        recovery.rollback_recovery(conn, manifest)
    assert not any("DELETE FROM" in call.args[0] for call in conn.execute.call_args_list)


@pytest.mark.parametrize("damage", ["dump", "cluster_system_identifier", "database"])
def test_rollback_requires_verified_backup_before_transaction(rollback_case, monkeypatch, damage):
    conn, manifest, _ = rollback_case
    monkeypatch.setattr(recovery, "load_or_create_manifest", lambda: manifest)
    recovery.write_recovery_checksums(verified_journal=recovery._sha256(recovery.JOURNAL_PATH))
    original = recovery.CHECKSUM_PATH.read_bytes()
    if damage == "dump":
        recovery.BASELINE_DUMP.write_bytes(b"sample")
    else:
        baseline = json.loads(recovery.BASELINE_PATH.read_text())
        recovery.BASELINE_PATH.write_text(json.dumps({**baseline, damage: "different"}))
    assert recovery.main(["--rollback"]) == 2
    conn.transaction.assert_not_called()
    assert not (recovery.EVIDENCE / "rollback_result.json").exists()
    assert recovery.CHECKSUM_PATH.read_bytes() == original


@pytest.fixture
def verified_batches(manifest_source, isolated_recovery, monkeypatch):
    manifest = build_manifest()
    monkeypatch.setattr(recovery, "load_or_create_manifest", lambda: manifest)
    baseline = json.loads(recovery.BASELINE_PATH.read_text())
    monkeypatch.setattr(recovery, "_base_baseline", lambda *args, **kwargs: baseline)
    conn = isolated_recovery
    conn.transaction.return_value = nullcontext()
    conn.execute.return_value.fetchall.return_value = []
    data = {}
    cutoffs = {}
    journal = recovery.open_journal(resume=False, manifest=manifest)
    canary_inserted = False
    for item in manifest["series"]:
        identity = tuple(item["identity"])
        start = item["origin_ms"]
        step = item["interval_ms"]
        cutoffs[step] = start + 3 * step
        rows = [
            candle_row(identity, Candle(
                item["symbol"], identity[3], ts, ts + step - 1,
                Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"),
                Decimal("10"), Decimal("1000"), 20, True,
                "mark" if identity[-1] == "mark" else "trade", Decimal("6"), Decimal("650"),
            ))
            for ts in (start, start + step, start + 2 * step)
        ]
        conn.cursor.return_value = nullcontext(Mock(rowcount=1))
        if not canary_inserted and identity[3:] == ("1m", "futures"):
            recovery._insert_rows(conn, journal, rows[:1], batch_id="transactional-canary")
            journal.write({"type": "canary_rolled_back", "identity": identity,
                           "timestamp": start}, durable=True)
            canary_inserted = True
        # 先有中间一行，另一个批次在其前后补齐两行。
        recovery._insert_rows(conn, journal, rows[1:2], batch_id=":".join(identity))
        conn.cursor.return_value = nullcontext(Mock(rowcount=2))
        recovery._insert_rows(conn, journal, rows[::2], batch_id=":".join(identity) + ":gaps")
        for row in rows:
            del row["identity"]
        data[identity] = rows
    journal.close()
    recovery.REPORT_PATH.write_text(json.dumps({"cutoff_by_interval_ms": cutoffs}))
    recovery.write_recovery_checksums(verified_journal=journal.digest)

    class Cursor:
        def execute(self, sql, args):
            self.rows = data[args[:5]]

        def __iter__(self):
            return iter(self.rows)

    def execute(sql, args=None):
        result = Mock()
        if "first_timestamp" in sql:
            rows = data[args]
            result.fetchone.return_value = {
                "rows": len(rows), "first_timestamp": rows[0]["timestamp"],
                "last_timestamp": rows[-1]["timestamp"],
            }
        elif "FROM quant.candles WHERE source_key=%s" in sql:
            result.fetchone.return_value = {"count": sum(len(rows) for rows in data.values())}
        elif "FULL OUTER JOIN" in sql:
            result.fetchone.return_value = {
                "source_missing": 0, "mirror_missing": 0,
                "different": int(data[args[:5]] != data[args[7:12]]),
            }
        else:
            result.fetchone.return_value = {"count": len(data)}
        return result

    conn.cursor.side_effect = lambda **kwargs: nullcontext(Cursor())
    conn.execute.side_effect = execute
    return data


@pytest.mark.parametrize("kind", [
    "mark", "mirrors", "unconfirmed", "unconfirmed_canary", "unrecorded", "duplicate",
])
def test_verify_requires_exact_committed_payloads(verified_batches, kind):
    assert recovery.main(["--verify"]) == 0
    report = recovery.EVIDENCE / "verification.json"
    original = report.read_bytes()
    if kind not in {"mark", "mirrors"}:
        lines = recovery.JOURNAL_PATH.read_bytes().splitlines(keepends=True)
        assert json.loads(lines[-1])["type"] == "batch_committed"
        assert json.loads(lines[-5])["type"] == "batch_started"
        if kind == "unconfirmed":
            lines.pop()
        elif kind == "unconfirmed_canary":
            lines = [line for line in lines if json.loads(line)["type"] != "canary_rolled_back"]
        elif kind == "unrecorded":
            del lines[-5:]
        else:
            lines.extend(lines[-5:])
        recovery.JOURNAL_PATH.write_bytes(b"".join(lines))
        recovery.write_recovery_checksums(verified_journal=recovery._sha256(recovery.JOURNAL_PATH))
    elif kind == "mark":
        key = next(key for key in verified_batches if key[3:] == ("1h", "mark"))
        verified_batches[key][-1]["close"] = 100.5
    else:
        key = next(key for key in verified_batches if key[4] == "orderflow")
        for series in (key, (*key[:4], "futures")):
            verified_batches[series][-1]["close"] = 100.5
    checksums = recovery.CHECKSUM_PATH.read_bytes()
    assert recovery.main(["--verify"]) == 2
    assert report.read_bytes() == original
    assert recovery.CHECKSUM_PATH.read_bytes() == checksums


def test_verify_rejects_extra_source_rows_outside_manifest_windows(
    verified_batches, isolated_recovery,
):
    data_rows = sum(len(rows) for rows in verified_batches.values())
    original = isolated_recovery.execute.side_effect

    def execute(sql, args=None):
        if "FROM quant.candles WHERE source_key=%s" in sql:
            result = Mock()
            result.fetchone.return_value = {"count": data_rows + 1}
            return result
        return original(sql, args)

    isolated_recovery.execute.side_effect = execute
    assert recovery.main(["--verify"]) == 1
    report = json.loads((recovery.EVIDENCE / "verification.json").read_text())
    assert {"source_rows": data_rows + 1, "verified_rows": data_rows} in report["failures"]


def test_checksum_refresh_cannot_register_changed_backup(rollback_case):
    digest = recovery._sha256(recovery.JOURNAL_PATH)
    recovery.write_recovery_checksums(verified_journal=digest)
    original = recovery.CHECKSUM_PATH.read_bytes()
    recovery.BASELINE_DUMP.write_bytes(b"sample")
    with pytest.raises(RuntimeError, match="dump"):
        recovery.write_recovery_checksums(verified_journal=digest)
    assert recovery.CHECKSUM_PATH.read_bytes() == original


def test_rollback_rejects_replaced_dump_and_baseline(rollback_case):
    conn, manifest, _ = rollback_case
    recovery.write_recovery_checksums(verified_journal=recovery._sha256(recovery.JOURNAL_PATH))
    original = recovery.CHECKSUM_PATH.read_bytes()
    recovery.BASELINE_DUMP.write_bytes(b"sample")
    saved = json.loads(recovery.BASELINE_PATH.read_text())
    saved["dump_sha256"] = recovery._sha256(recovery.BASELINE_DUMP)
    recovery.BASELINE_PATH.write_text(json.dumps(saved))
    with pytest.raises(RuntimeError, match="baseline"):
        recovery.rollback_recovery(conn, manifest)
    conn.transaction.assert_not_called()
    assert recovery.CHECKSUM_PATH.read_bytes() == original


def test_rollback_requires_existing_backup_checksums(rollback_case):
    conn, manifest, _ = rollback_case
    lines = recovery.CHECKSUM_PATH.read_text().splitlines(keepends=True)
    recovery.CHECKSUM_PATH.write_text("".join(
        line for line in lines if recovery.BASELINE_DUMP.name not in line
    ))
    with pytest.raises(RuntimeError, match="baseline"):
        recovery.rollback_recovery(conn, manifest)
    conn.transaction.assert_not_called()


@pytest.mark.parametrize("args", [["--apply"], ["--watch"], ["--canary"]])
@pytest.mark.parametrize("state", ["unconfirmed", "rolled_back", "missing_rollback_report"])
def test_resume_rejects_ambiguous_and_rolled_back_journals(
    args, state, verified_batches, monkeypatch,
):
    if state == "unconfirmed":
        lines = recovery.JOURNAL_PATH.read_bytes().splitlines(keepends=True)
        assert json.loads(lines[-1])["type"] == "batch_committed"
        recovery.JOURNAL_PATH.write_bytes(b"".join(lines[:-1]))
    else:
        rollback = recovery.EVIDENCE / "rollback_result.json"
        rollback.write_text(json.dumps({
            "status": "rolled_back",
            "journal_sha256": recovery._sha256(recovery.JOURNAL_PATH),
        }))
    recovery.write_recovery_checksums(verified_journal=recovery._sha256(recovery.JOURNAL_PATH))
    if state == "missing_rollback_report":
        rollback.unlink()
    original = recovery.CHECKSUM_PATH.read_bytes(), recovery.JOURNAL_PATH.read_bytes()
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))
    cycle = Mock(side_effect=RuntimeError("unexpected write"))
    monkeypatch.setattr(recovery, "run_cycle", cycle)
    monkeypatch.setattr(recovery, "run_canary", cycle)

    assert recovery.main([*args, "--resume"]) == 2
    cycle.assert_not_called()
    assert original == (recovery.CHECKSUM_PATH.read_bytes(), recovery.JOURNAL_PATH.read_bytes())
    assert not recovery.STATUS_PATH.exists()


@pytest.mark.parametrize("mode", ["--apply", "--watch", "--canary"])
def test_failed_rollback_report_cannot_reopen_journal(
    mode, verified_batches, isolated_recovery, monkeypatch,
):
    conn = isolated_recovery
    conn.cursor.side_effect = None
    conn.cursor.return_value = Mock()
    conn.cursor.return_value.copy.return_value = nullcontext(Mock())
    conn.execute.side_effect = None
    conn.execute.return_value.fetchone.return_value = {"count": 0, "mismatch_count": 0, "missing_count": 0}
    conn.execute.return_value.rowcount = 3
    write = recovery._atomic_json
    report = recovery.EVIDENCE / "rollback_result.json"
    original = recovery.CHECKSUM_PATH.read_bytes()
    completed = []

    def fail_report(path, data):
        if path == report:
            completed.append(data["status"])
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(recovery, "_atomic_json", fail_report)
    assert recovery.main(["--rollback"]) == 2
    assert completed == ["rolled_back"] and not report.exists()
    assert recovery.CHECKSUM_PATH.read_bytes() == original
    cycle = Mock(side_effect=RuntimeError("unexpected write"))
    monkeypatch.setattr(recovery, "ensure_recovery_baseline", lambda *_: None)
    monkeypatch.setattr(recovery, "run_cycle", cycle)
    monkeypatch.setattr(recovery, "run_canary", cycle)
    monkeypatch.setattr(recovery.time, "sleep", Mock(side_effect=RuntimeError("stop watch")))
    assert recovery.main([mode, "--resume"]) == 2
    cycle.assert_not_called()
    monkeypatch.setattr(recovery, "_atomic_json", write)
    conn.execute.return_value.rowcount = 0
    assert recovery.main(["--rollback"]) == 0
    assert json.loads(report.read_text())["base_snapshot_restored"]


def test_rollback_marker_must_be_durable_before_commit(rollback_case, monkeypatch):
    conn, manifest, _ = rollback_case
    transaction = Mock()
    transaction.__enter__ = Mock()
    transaction.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = transaction
    monkeypatch.setattr(recovery, "_atomic_json", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        recovery.rollback_recovery(conn, manifest)
    assert transaction.__exit__.call_args.args[0] is OSError
