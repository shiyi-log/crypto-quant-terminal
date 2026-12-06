"""R11 当前运行状态与历史快照应从不同位置读取。"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.api import auth_service
from core.research import r11_paths
from core.research.r11_paths import snapshot_root
from tools import r11_forward_watchdog as watchdog
from tools import run_r11_forward_paper_t032 as runner


def test_scheduled_runner_refuses_to_start_a_fresh_ledger(tmp_path, monkeypatch, capsys):
    output = tmp_path / "missing"
    monkeypatch.setattr(sys, "argv", ["r11", "--output", str(output), "--daily", "--record-entry"])

    def unexpected_run(*args, **kwargs):
        pytest.fail("无法续跑时不得创建新账本或查询行情")

    monkeypatch.setattr(runner, "run", unexpected_run)
    with pytest.raises(SystemExit) as stopped:
        runner.main()
    assert stopped.value.code == 2
    assert "R11 续跑状态缺失" in capsys.readouterr().err
    assert not output.exists()


def test_watchdog_refuses_missing_runtime_without_creating_output(tmp_path, monkeypatch, capsys):
    output = tmp_path / "missing"
    monkeypatch.setenv("QUANT_R11_FORWARD_ROOT", str(output))
    assert watchdog.main() == 2
    assert "R11 续跑状态缺失" in capsys.readouterr().err
    assert not output.exists()


def test_authenticated_read_uses_snapshot_only_without_runtime_override(tmp_path, monkeypatch):
    monkeypatch.delenv("QUANT_R11_FORWARD_ROOT", raising=False)
    snapshot = snapshot_root(tmp_path)
    snapshot.parent.mkdir(parents=True)
    snapshot.symlink_to(snapshot_root(), target_is_directory=True)
    monkeypatch.setattr(auth_service, "ROOT", str(tmp_path))
    monkeypatch.setattr(auth_service, "verify_token", lambda token: token == "test")
    request = SimpleNamespace(_bearer=lambda: "test", _send=lambda code, body: (code, body))
    handler = auth_service.Handler._local_r11_forward

    code, body = handler(request)
    assert code == 200
    assert body["artifact_source"] == "snapshot"
    assert body["updated_at"]

    configured = tmp_path / "configured"
    monkeypatch.setenv("QUANT_R11_FORWARD_ROOT", str(configured))
    code, _ = handler(request)
    assert code == 404

    configured.mkdir()
    for track in ("conditional", "unconditional"):
        (configured / f"{track}_equity_daily.jsonl").write_text(
            '{"timestamp_iso":"2026-11-20T00:00:00+00:00","equity":50000}\n', encoding="utf-8"
        )
    code, body = handler(request)
    assert code == 200
    assert body["artifact_source"] == "runtime"
    assert body["updated_at"] == "2026-11-20T00:00:00+00:00"


def test_runner_rejects_a_symlink_to_the_archived_snapshot(tmp_path):
    output = tmp_path / "snapshot_alias"
    output.symlink_to(snapshot_root(), target_is_directory=True)
    with pytest.raises(ValueError, match="历史快照为只读证据"):
        runner.run(output, dry_run_lifecycle=True)


@pytest.mark.parametrize("use_cli", [False, True], ids=("Python", "CLI"))
def test_default_dry_run_is_disposable_and_preserves_snapshot(tmp_path, monkeypatch, use_cli):
    runtime_dir = tmp_path / "database" / "runtime" / r11_paths.DIRECTORY
    monkeypatch.delenv("QUANT_R11_FORWARD_ROOT", raising=False)
    monkeypatch.setattr(runner, "runtime_root", lambda: runtime_dir)
    monkeypatch.setattr(runner, "load_environment", lambda _root: None)
    used = []

    def process(output, **kwargs):
        assert kwargs["dry_run_lifecycle"]
        assert output.is_dir()
        used.append(output)
        return {}

    monkeypatch.setattr(runner, "process", process)
    if use_cli:
        monkeypatch.setattr(sys, "argv", ["r11", "--dry-run-lifecycle"])
        runner.main()
    else:
        report = runner.run(dry_run_lifecycle=True)
        assert report["run_mode"] == "dry_run"
        assert Path(report["state_paths"]["conditional"]).parent == used[0]

    assert len(used) == 2 and used[0] == used[1]
    assert not used[0].exists()
    assert not runtime_dir.exists()
    assert r11_paths.read_root(tmp_path) == (snapshot_root(tmp_path), "snapshot")


def test_dry_run_rejects_explicit_configured_runtime_before_processing(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "configured"
    monkeypatch.setenv("QUANT_R11_FORWARD_ROOT", str(runtime_dir))

    def unexpected_process(*args, **kwargs):
        pytest.fail("试跑不得查询或写入已配置的正式账本")

    monkeypatch.setattr(runner, "process", unexpected_process)
    with pytest.raises(ValueError, match="试跑.*正式账本"):
        runner.run(runtime_dir / "subdir", dry_run_lifecycle=True)
    assert not runtime_dir.exists()
