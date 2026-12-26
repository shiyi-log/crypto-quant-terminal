"""API 生命周期内的 Demo 执行服务。只恢复本地工作流，不推进订单。"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from packages.execution import BinanceDemoExecutionPort, OrderStatus

from .service import ExecutionService, SQLiteWorkflowStore


class DemoExecutionRuntime:
    """提交许可属于适配器，不能代替自动执行授权、对账和风控。"""

    def __init__(self, directory: Path, api_key: str, port: BinanceDemoExecutionPort) -> None:
        # 每个 Demo API Key 独立恢复。文件名不使用密钥原文或提交许可标记。
        namespace = hashlib.sha256(f"binance-usdm-demo\0{api_key}".encode()).hexdigest()
        self.store: SQLiteWorkflowStore | None = None
        self.service: ExecutionService | None = None
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.store = SQLiteWorkflowStore(directory / f"{namespace}.sqlite3")
            self.service = ExecutionService(
                port=port, store=self.store, execution_enabled=False, allow_increase=False,
            )
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
            # 保留原库供排查。损坏或不可读时禁止改用空库或内存工作流。
            self.close()

    @property
    def blocker(self) -> str | None:
        """只读内存状态，健康检查不触发数据库、交易所或钥匙串请求。"""
        if self.service is None:
            return "demo_workflow_store_unavailable"
        if self.service.has_open_work() or any(
            item.status is OrderStatus.QUARANTINED for item in self.service.workflows
        ):
            return "demo_execution_recovery_required"
        return None

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
        self.service = None
