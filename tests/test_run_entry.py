"""入口文件迁移验收：run.py 替代 manage.py 成为规范操作入口。

验证项：
  - run.py 存在且 --help 正常退出（exit 0）
  - 无参数调用选择所有受管服务，并默认跟随日志
  - 旧入口 manage.py 不再保留于根目录
"""

import subprocess
import sys
from pathlib import Path

import pytest

from core.runtime import manage

ROOT = Path(__file__).resolve().parents[1]
RUN_PY = ROOT / "run.py"
MANAGE_PY = ROOT / "manage.py"
PYTHON = sys.executable


def test_run_py_exists():
    """run.py 必须存在于根目录。"""
    assert RUN_PY.is_file(), "run.py 在根目录缺失"


def test_manage_py_removed():
    """manage.py 不应保留于根目录；实现已移至 core/runtime/manage.py。"""
    assert not MANAGE_PY.exists(), (
        "根目录 manage.py 应已替换为 run.py；"
        "实现保留在 core/runtime/manage.py"
    )


def test_help_exits_zero():
    """run.py --help 应打印用法并以 exit 0 退出。"""
    result = subprocess.run(
        [PYTHON, str(RUN_PY), "--help"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, (
        f"--help 应返回 0，实际 {result.returncode}\n"
        f"stdout: {result.stdout[:500]}\nstderr: {result.stderr[:500]}"
    )
    output = result.stdout + result.stderr
    assert "usage" in output.lower(), "帮助输出应包含 usage 信息"


def test_one_click_selects_registered_services_and_follows_logs(monkeypatch, tmp_path):
    """以替身生命周期捕获一键操作，避免启动实际服务。"""
    calls = []
    monkeypatch.setenv("QUANT_STRATEGY_LAB_RESEARCH_ID", "test-research")
    monkeypatch.setenv("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", "test-scope")
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    monkeypatch.setattr(manage, "load_environment", lambda _root: None)
    monkeypatch.setattr(manage, "run_lifecycle", lambda action, specs, root:
                        calls.append((action, tuple(s.name for s in specs), root)) or 0)
    monkeypatch.setattr(manage, "_run_logs", lambda specs, root, *, lines, follow:
                        calls.append(("logs", tuple(s.name for s in specs), root, lines, follow)),
                        raising=False)
    assert manage.main([]) == 0
    expected = tuple(manage.services(tmp_path))
    assert {"api", "auth", "web", "market", "sync"} <= set(expected)
    assert calls == [("start", expected, tmp_path), ("logs", expected, tmp_path, 20, True)]


@pytest.mark.parametrize(("argv", "action"), [([], "start"), (["restart"], "restart")])
@pytest.mark.parametrize("missing", ["QUANT_STRATEGY_LAB_RESEARCH_ID", "QUANT_STRATEGY_LAB_ACCOUNT_SCOPE"])
def test_unconfigured_strategy_lab_does_not_block_automatic_start(
    monkeypatch, tmp_path, capsys, argv, action, missing,
):
    calls = []
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    monkeypatch.setattr(manage, "load_environment", lambda _root: None)
    monkeypatch.setenv("QUANT_STRATEGY_LAB_RESEARCH_ID", "test-research")
    monkeypatch.setenv("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", "test-scope")
    monkeypatch.setenv(missing, "  ")
    monkeypatch.setattr(manage, "run_lifecycle", lambda operation, specs, root:
                        calls.append((operation, tuple(s.name for s in specs))) or 0)
    monkeypatch.setattr(manage, "_run_logs", lambda *args, **kwargs: None)

    assert manage.main(argv) == 0
    assert calls == [(action, tuple(name for name in manage.services(tmp_path) if name != "strategy-lab"))]
    message = capsys.readouterr().out
    assert "跳过启动" in message and missing in message


def test_explicit_strategy_lab_start_requires_identity(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    monkeypatch.setattr(manage, "load_environment", lambda _root: None)
    monkeypatch.setattr(manage, "find_processes", lambda *args, **kwargs: [])
    monkeypatch.delenv("QUANT_STRATEGY_LAB_RESEARCH_ID", raising=False)
    monkeypatch.delenv("QUANT_STRATEGY_LAB_ACCOUNT_SCOPE", raising=False)
    monkeypatch.setattr(manage, "run_lifecycle", lambda action, specs, root:
                        int(not all(manage.start_service(spec, root) for spec in specs)))

    assert manage.main(["start", "strategy-lab", "--detach"]) == 1
    assert "strategy-lab 缺少风险闸门身份" in capsys.readouterr().err
