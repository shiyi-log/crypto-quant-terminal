"""R11 双轨前向模拟的运行路径与只读历史证据边界。"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = "r11_forward_paper_t032_20261025"
SPECS = ROOT / "core/research/resources/r11/specs"
REQUIRED_STATE = ("conditional_dvol_history.jsonl",) + tuple(
    f"{track}_{filename}"
    for track in ("conditional", "unconditional")
    for filename in ("equity_state.json", "equity_daily.jsonl", "ledger_events.jsonl", "snapshots.jsonl")
)


def _configured_root(project: Path) -> Path | None:
    configured = os.environ.get("QUANT_R11_FORWARD_ROOT", "").strip()
    return project / Path(configured).expanduser() if configured else None


def runtime_root(project: Path = ROOT) -> Path:
    """返回可写运行位置；仓库快照不参与运行状态的选择。"""
    return _configured_root(project) or project / "database/runtime" / DIRECTORY


def snapshot_root(project: Path = ROOT) -> Path:
    return project / "core/research/resources/r11/snapshot"


def read_root(project: Path = ROOT) -> tuple[Path, str]:
    """显式运行路径优先；只在默认运行目录缺席时回退到历史快照。"""
    path = runtime_root(project)
    snapshot = snapshot_root(project)
    if path.resolve().is_relative_to(snapshot.resolve()):
        return path, "snapshot"
    if _configured_root(project) is not None or path.exists() or path.is_symlink():
        return path, "runtime"
    return snapshot, "snapshot"


def require_writable_root(path: Path) -> None:
    if path.resolve().is_relative_to(snapshot_root().resolve()):
        raise ValueError("R11 历史快照为只读证据，请选择独立运行目录")


def require_resume_state(path: Path) -> None:
    """拒绝缺失或空白的账本，避免更新任务从初始权益另起一条历史。"""
    require_writable_root(path)
    missing = [name for name in REQUIRED_STATE
               if not (path / name).is_file() or (path / name).stat().st_size == 0]
    if missing:
        raise ValueError("R11 续跑状态缺失：" + "、".join(missing)
                         + "。请核实并迁移现有账本，或通过 QUANT_R11_FORWARD_ROOT 指定其目录。")
