"""Contract tests for the isolated historical inventory."""

import json
import pytest


@pytest.fixture
def audit():
    from tools import audit_postgres_history

    return audit_postgres_history


def test_only_explicit_loopback_configuration_can_be_used(audit, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    monkeypatch.setenv("QUANT_DATABASE_URL", "ignored")
    for host in ("0.0.0.0", "other.invalid", "127.0.0.1?hostaddr=192.0.2.3"):
        env.write_text(f"QUANT_DATABASE_URL='host={host} port=5433 dbname=sample user=sample'\n")
        with pytest.raises(ValueError):
            audit.connection_settings(env)
    env.write_text("QUANT_DATABASE_URL='host=127.0.0.1 port=5433 dbname=sample user=sample'\n")
    assert audit.connection_settings(env)["host"] == "127.0.0.1"


def test_one_internal_gap_and_bad_close_do_not_disappear_in_equal_row_count(audit):
    key = ("binance", "futures", "BTC/USDT:USDT", "1m", "futures")
    rows = [(0, True, True), (0, True, True), (120000, False, True)]
    series = audit.inspect_series(key, rows, (3, 0, 120000))
    assert series["missing"] == 1
    assert series["gaps"] == [[60000, 120000]]
    assert series["duplicates"] == 1
    assert series["not_closed"] == 1
    assert not series["ok"]


def test_slot_alignment_and_metadata_checked_separately(audit):
    key = ("binance", "spot", "BTC/USDT", "5m", "spot")
    series = audit.inspect_series(key, [(0, True, True), (300000, True, True)], (2, 0, 300000))
    assert series["ok"]
    bad = audit.inspect_series(key, [(0, True, False), (300001, True, True)], (2, 0, 300000))
    assert not bad["ok"] and bad["misaligned"] == 1 and not bad["metadata_matches"]
    assert bad["invalid_ohlcv"] == 1


def test_mismatched_cluster_and_writable_session_refused(audit):
    for actual, mode in [("122", "on"), ("123", "off")]:
        with pytest.raises(RuntimeError):
            audit.require_identity("123", actual, mode)


def test_failure_does_not_disclose_connection_string(audit, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("QUANT_DATABASE_URL='bad-private-configuration'")
    assert audit.main(["--env-file", str(env), "--system-id", "123"]) == 2
    output = capsys.readouterr()
    assert "bad-private-configuration" not in output.out + output.err
    assert not json.loads(output.out)["ok"]
