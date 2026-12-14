"""本机专用的只读预览。在独立进程监听前调用，沿用既有认证与只读数据库。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from data_sync import clean_payload, public_source
from iterations_api import iterations_payload

_GET_PATHS = frozenset({
    "/auth/me", "/auth/health", "/api/locals/ops", "/api/locals/iterations",
    "/api/locals/gates", "/api/locals/database/status", "/api/locals/services",
    "/api/locals/runtime-health", "/api/v1/balance", "/api/v1/status",
    "/api/v1/show_config", "/api/v1/profit", "/api/locals/klines", "/api/locals/ohlcv",
})
_FACTOR_FIELDS = ("factor", "group", "ic_recent", "t_recent", "status")
_HISTORY = "auto_iteration_history.jsonl"
_CURRENT = "auto_iteration_status.json"


def _read(path: Path) -> tuple[Any, float]:
    """只在启动阶段读取固定的公开输入，不接受请求参数。"""
    if path.parent.is_symlink() or not public_source(path, path.parent) or not path.is_file():
        raise ValueError("invalid snapshot")
    before = path.stat()
    if before.st_size > 32 * 1024 * 1024:
        raise ValueError("snapshot too large")
    with path.open(encoding="utf-8") as stream:
        data = ([json.loads(line) for line in stream if line.strip()]
                if path.suffix == ".jsonl" else json.load(stream))
    after = path.stat()
    if before.st_ino != after.st_ino or before.st_mtime_ns != after.st_mtime_ns:
        raise ValueError("snapshot changed")
    return clean_payload(data), before.st_mtime


def _monitor_time(value: str) -> str:
    # monitor.py 的快照和历史记录均使用北京时间。
    stamp = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return stamp.replace(tzinfo=ZoneInfo("Asia/Shanghai")).isoformat()


def _historical_ic(directory: Path) -> dict | None:
    try:
        history, _ = _read(directory / "ops_history.jsonl")
        latest = history[-1]
        values = latest["ic"]
        if not isinstance(values, dict) or not values or not all(
            re.fullmatch(r"[a-z0-9_]{1,64}", k) and type(v) in (int, float) and -1 <= v <= 1
            for k, v in values.items()
        ):
            return None
        return {"observed_at": _monitor_time(latest["t"]), "values": values}
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def _factor_snapshot(directory: Path) -> dict | None:
    try:
        ops, _ = _read(directory / "ops_status.json")
        rows = ops["factors"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return None
        result = {"source": "local_snapshot", "snapshot_at": _monitor_time(ops["generated_at"]),
                  "factors": [{k: row[k] for k in _FACTOR_FIELDS if k in row
                               and not isinstance(row[k], (dict, list))} for row in rows]}
        if not rows and (archive := _historical_ic(directory)):
            result["historical_ic"] = archive
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _iteration_snapshot(directory: Path) -> dict | None:
    try:
        history, stamp = _read(directory / _HISTORY)
        if not history or not all(isinstance(row, dict) for row in history):
            return None
        current = None
        if (directory / _CURRENT).exists():
            current, current_stamp = _read(directory / _CURRENT)
            if not isinstance(current, dict):
                return None
            stamp = max(stamp, current_stamp)

        class Snapshot:
            def read_events(self, key):
                return history if key == _HISTORY else []

            def get_document(self, key):
                return current if key == _CURRENT else None

        # 保留正式视图的去重、终态和字段规则。只缓存接口允许的最大一页。
        payload = iterations_payload(Snapshot(), limit=100)
        if not payload["total"]:
            return None
        return {**payload, "source": "local_snapshot",
                "snapshot_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def viewer_handler(auth: ModuleType, directory: Path) -> type:
    """只在独立预览进程初始化。禁用新行情入队，绝不关闭运行中的归档服务。"""
    writer = auth._kline_archive
    if writer.status["running"] or writer.status["pending_rows"] or not writer.close(timeout=0):
        raise RuntimeError("viewer requires an unused archive writer")
    factors = _factor_snapshot(directory)
    runs = _iteration_snapshot(directory)
    paths = _GET_PATHS | {auth.ORDERFLOW_STATS_PATH, auth.STRATEGY_REPLAY_ACCOUNTS}

    class LocalReader(auth.Handler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path in paths or auth.STRATEGY_REPLAY_ROUTE.fullmatch(path):
                return super().do_GET()
            self.close_connection = True
            return self._send(404, {"detail": "该接口未在本机只读预览中开放"})

        def _send(self, code, payload=None, *args, **kwargs):
            # 只有既有处理器完成鉴权、参数检查和数据库查询后才补充缺失的事实。
            url = urlsplit(self.path)
            if url.path == "/api/locals/ops" and code == 404 and factors is not None:
                code, payload = 200, factors
            elif (url.path == "/api/locals/iterations" and code == 200 and runs is not None
                  and payload.get("total") == 0):
                limit = int(parse_qs(url.query).get("limit", ["50"])[0])
                payload = {**runs, "items": runs["items"][:limit]}
            elif url.path == "/api/locals/klines":
                if code == 200:
                    payload = {**payload, "storage": "disabled"}
                elif code == 502:
                    payload = {"detail": "实时行情暂时不可用，请稍后重试或查看归档行情"}
            return super()._send(code, payload, *args, **kwargs)

        def do_POST(self):
            if self.path in {"/auth/login", "/auth/auto-login", "/auth/logout"}:
                return super().do_POST()
            return self.reject_write()

        def reject_write(self):
            self.close_connection = True
            return self._send(405, {"detail": "本机预览仅供读取"}, allow="GET, OPTIONS")

        do_DELETE = do_PATCH = do_PUT = reject_write

        def log_message(self, *_args):
            pass

    return LocalReader
