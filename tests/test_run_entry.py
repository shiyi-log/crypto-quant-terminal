"""入口文件迁移验收：run.py 替代 manage.py 成为规范操作入口。

验证项：
  - run.py 存在且 --help 正常退出（exit 0）
  - 无参数调用不自动启动服务，以非零退出码拒绝（exit 2）
  - 旧入口 manage.py 不再保留于根目录
"""

import subprocess
import sys
from pathlib import Path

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


def test_no_args_exits_nonzero_no_daemon():
    """无参数调用应立即退出（exit 2），不启动任何后台服务。"""
    result = subprocess.run(
        [PYTHON, str(RUN_PY)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=10,
    )
    assert result.returncode != 0, (
        "无参数调用不应以 0 退出；必须明确指定子命令"
    )
    # 确认没有启动任何子进程（argparse 在解析阶段就退出，不进入 main 逻辑）
    assert result.returncode == 2, (
        f"无参数时 argparse 应返回 2，实际 {result.returncode}\n"
        f"stderr: {result.stderr[:500]}"
    )
