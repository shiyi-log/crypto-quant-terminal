"""只读预览回归。使用独立的身份目录和请求处理器，不监听端口。"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools.local_web_viewer import viewer_handler


@pytest.fixture
def auth(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_AUTH_DIR", str(tmp_path / "identity"))
    path = Path(__file__).resolve().parents[1] / "auth_service.py"
    spec = importlib.util.spec_from_file_location("viewer_test_auth", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._store = Mock()
    module._store.get_document.return_value = None
    module._store.read_events.return_value = []
    module.verify_token = Mock(return_value="test-user")
    return module


def request(handler, path, method="GET"):
    obj = object.__new__(handler)
    obj.path = path
    obj.headers = {}
    obj.wfile = io.BytesIO()
    obj.send_response = Mock()
    obj.send_header = obj.end_headers = Mock()
    getattr(obj, f"do_{method}")()
    return obj.send_response.call_args.args[0], json.loads(obj.wfile.getvalue())


def test_private_reads_require_login_and_mutations_stay_disabled(auth, tmp_path):
    viewer = viewer_handler(auth, tmp_path)
    auth.verify_token.return_value = None
    for name in ("ops", "klines", "ohlcv", "iterations"):
        assert request(viewer, f"/api/locals/{name}")[0] == 401
    assert request(viewer, "/api/locals/ops/other")[0] == 404
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        assert request(viewer, "/api/locals/klines", method)[0] == 405
    assert not auth._store.mock_calls


def test_snapshot_is_projected_only_at_startup_with_database_priority(auth, tmp_path):
    ops = tmp_path / "ops_status.json"
    ops.write_text(json.dumps({"generated_at": "2026-10-31 14:10:35",
                               "factors": [{"factor": "mom", "ic_recent": 0, "config": "hidden"}],
                               "strategy": "hidden"}))
    history = tmp_path / "auto_iteration_history.jsonl"
    history.write_text('{"run_id":"old","status":"failed"}\n'
                       '{"run_id":"new","status":"rejected","config":"hidden",'
                       '"gate":{"valid":true,"passed":false,"values":{"trades":120}}}\n')
    (tmp_path / "auto_iteration_status.json").write_text('{"run_id":"new","status":"running"}')
    viewer = viewer_handler(auth, tmp_path)
    ops.unlink()
    history.unlink()
    status, factors = request(viewer, "/api/locals/ops")
    assert status == 200 and factors["source"] == "local_snapshot"
    assert factors["snapshot_at"] == "2026-10-31T14:10:35+08:00"
    assert factors["factors"] == [{"factor": "mom", "ic_recent": 0}]
    assert "hidden" not in str(factors)
    status, runs = request(viewer, "/api/locals/iterations?limit=1")
    assert status == 200 and runs["source"] == "local_snapshot" and runs["snapshot_at"]
    assert runs["total"] == 2 and len(runs["items"]) == 1
    assert runs["items"][0]["research_verdict"] == "rejected"
    assert "hidden" not in str(runs)
    assert request(viewer, "/api/locals/iterations?limit=0")[0] == 400
    auth._store.read_events.return_value = [{"run_id": "synced", "status": "failed"}]
    runs = request(viewer, "/api/locals/iterations")[1]
    assert runs["total"] == 1 and runs["items"][0]["run_id"] == "synced"
    assert "source" not in runs
    auth._store.get_document.return_value = {"factors": []}
    assert request(viewer, "/api/locals/ops") == (200, {"factors": []})


def test_unusable_sources_do_not_recover_partial_records_or_cover_database_errors(auth, tmp_path):
    target = tmp_path / "other"
    target.write_text('{"factors":[],"generated_at":"2026-10-31 14:10:35"}')
    (tmp_path / "ops_status.json").symlink_to(target)
    (tmp_path / "auto_iteration_history.jsonl").write_text('{"run_id":"valid"}\n{')
    viewer = viewer_handler(auth, tmp_path)
    assert request(viewer, "/api/locals/ops")[0] == 404
    assert request(viewer, "/api/locals/iterations")[1]["items"] == []
    auth._store.read_events.side_effect = auth.psycopg.OperationalError("hidden")
    assert request(viewer, "/api/locals/iterations")[0] == 503


def test_quick_snapshot_preserves_empty_current_and_separate_historical_ic(auth, tmp_path):
    (tmp_path / "ops_status.json").write_text('{"generated_at":"2026-10-31 14:10:35","factors":[]}')
    (tmp_path / "ops_history.jsonl").write_text(
        '{"t":"2026-10-24 20:28:26","ic":{"vol_30d":0,"mom_1d":0.12},"near":3}\n')
    viewer = viewer_handler(auth, tmp_path)
    status, result = request(viewer, "/api/locals/ops")
    assert status == 200 and result["factors"] == []
    assert result["historical_ic"] == {
        "observed_at": "2026-10-24T20:28:26+08:00", "values": {"vol_30d": 0, "mom_1d": 0.12}}
    auth.verify_token.return_value = None
    assert request(viewer, "/api/locals/ops")[0] == 401


def test_live_and_archived_candles_do_not_start_an_archive_writer(auth, tmp_path, monkeypatch):
    viewer = viewer_handler(auth, tmp_path)
    live = io.BytesIO(b'[[1700000000000,"1","3","1","2","0"]]')
    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda *_a, **_kw: live)
    code, data = request(viewer, "/api/locals/klines?timeframe=1h")
    assert code == 200 and data["storage"] == "disabled" and data["length"] == 1
    assert not auth._kline_archive.status["running"]
    assert auth._kline_archive.status["pending_rows"] == 0
    assert not auth._store.mock_calls
    auth._store.get_candles.return_value = [{"timestamp": 1700000000000, "close": 2}]
    code, data = request(viewer, "/api/locals/ohlcv?timeframe=1h")
    assert code == 200 and data["source"] == "postgresql:binance-futures"
    assert len(auth._store.mock_calls) == 1
    auth._store.get_candles.return_value = []
    assert request(viewer, "/api/locals/ohlcv?timeframe=4h")[0] == 404
