"""Read-only runtime status provider for the dashboard.

The public market provider owns market observations.  This adapter adds the
local runtime readiness state without inventing account, order, fill, or
performance records.  It is deliberately fail closed.  A configured service
can report its own state through ``service_state`` while unconfigured services
remain explicitly unavailable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
import asyncio
import os
import sqlite3
import time
from uuid import uuid4
from pathlib import Path
from typing import Any

from apps.config import DemoConfig, RuntimeConfig, load_config
from apps.execution.demo import DemoExecutionRuntime
from apps.reconciliation.demo import reconcile_demo
from apps.supervisor.main import build_status
from packages.execution import BinanceDemoExecutionPort, DEMO_BASE_URL

from .market_provider import PublicMarketProvider
from packages.exchange.binance_account import (
    BinanceAccountClient,
    BinanceAccountCredentials,
    BinanceRequestError,
)
from .demo_credentials import DemoCredentialStore, DemoCredentialStoreError, DemoCredentials


ServiceState = Callable[[], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


def _common(source: str = "runtime_config") -> dict[str, Any]:
    return {"source": source, "read_only": True, "as_of_ms": None}


@dataclass(frozen=True, slots=True)
class _AccountEvidence:
    payload: dict[str, Any]
    checked_at_ms: int
    expires_at_ms: int

    def valid_at(self, now_ms: int) -> bool:
        return self.checked_at_ms <= now_ms < self.expires_at_ms


@dataclass(slots=True)
class RuntimeReadinessProvider:
    """Compose market data and local service readiness into one API provider."""

    market: PublicMarketProvider | None = None
    config: RuntimeConfig | None = None
    config_path: str | Path | None = None
    service_states: Mapping[str, ServiceState] | None = None
    credential_store: DemoCredentialStore | None = None
    demo_workflow_dir: Path = Path("data/demo-execution")
    demo_execution: DemoExecutionRuntime | None = field(default=None, init=False, repr=False)
    _account_task: asyncio.Task[_AccountEvidence | dict[str, Any]] | None = field(
        default=None, init=False, repr=False,
    )
    _account_cache: _AccountEvidence | None = field(default=None, init=False, repr=False)
    _started: bool = field(default=False, init=False)
    _persisted_demo_read: bool = field(default=False, init=False)
    _demo_credentials_unavailable: bool = field(default=False, init=False)
    _demo_credentials: DemoCredentials | None = None
    _demo_account_read_enabled: bool = False
    _settings_revision: str = field(default_factory=lambda: uuid4().hex, init=False)
    demo_execution_port: BinanceDemoExecutionPort = field(
        default_factory=BinanceDemoExecutionPort, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self.market = self.market or PublicMarketProvider()
        self.config = self.config or load_config(self.config_path)
        self.service_states = self.service_states or {}
        self.credential_store = self.credential_store or DemoCredentialStore()
        try:
            self._demo_credentials = self.credential_store.load()
        except DemoCredentialStoreError:
            self._demo_credentials = None
        saved_credentials = self._demo_credentials
        if saved_credentials is None:
            env_key = os.environ.get("BINANCE_DEMO_API_KEY", "").strip()
            env_secret = os.environ.get("BINANCE_DEMO_API_SECRET", "").strip()
            if env_key and env_secret:
                self._demo_credentials = DemoCredentials(env_key, env_secret)
        try:
            stored_read_enabled = self.credential_store.load_account_read_enabled()
        except DemoCredentialStoreError:
            stored_read_enabled = None
        configured_read_enabled = (
            self.config.demo.account_read_enabled
            if stored_read_enabled is None
            else stored_read_enabled
        )
        read = bool(configured_read_enabled and self._demo_credentials)
        submit = False
        self._persisted_demo_read = stored_read_enabled is True and saved_credentials is not None
        if self._persisted_demo_read and saved_credentials is not None:
            try:
                submit = self.credential_store.submission_enabled(saved_credentials)
            except DemoCredentialStoreError:
                pass  # An unreadable grant must never enable the order adapter.
        self._apply_demo_settings(read, submit)
        self._demo_credentials_unavailable = bool(configured_read_enabled and not read)

    def start(self) -> None:
        """仅在 API 启动后打开工作流库，导入模块和独立 CLI 不创建执行服务。"""
        assert self.config is not None
        self._started = True
        self._apply_demo_settings(
            self._demo_account_read_enabled, self.config.demo.order_submission_enabled,
        )
        self._check_demo_permission()

    def close(self) -> None:
        self._started = False
        self._detach_demo_execution()

    def _detach_demo_execution(self) -> None:
        self._account_task = None
        self._account_cache = None
        self._settings_revision = uuid4().hex
        self.demo_execution_port.enabled = False
        if self.demo_execution is not None:
            self.demo_execution.close()
            self.demo_execution = None

    def _runtime_status(self) -> dict[str, Any]:
        assert self.config is not None
        return build_status(
            self.config, demo_execution=self.demo_execution,
            demo_credentials_unavailable=self._demo_credentials_unavailable,
        )

    def _invalidate_demo_credentials(self) -> None:
        self._apply_demo_settings(False, False)
        self._demo_credentials_unavailable = True

    def _check_demo_permission(self) -> bool:
        """即使未开通提交许可，也要识别其他进程撤销读取或更换账户的操作。"""
        assert self.credential_store is not None
        if not self._persisted_demo_read:
            return False
        if not self._demo_account_read_enabled and not self._demo_credentials_unavailable:
            return False
        try:
            credentials = self.credential_store.load()
            if (
                credentials is None
                or credentials != self._demo_credentials
                or self.credential_store.load_account_read_enabled() is not True
            ):
                self._apply_demo_settings(False, False)
                self._demo_credentials = credentials
                self._demo_credentials_unavailable = False
                return False
            if self._demo_credentials_unavailable:
                # 恢复只读时不得沿用故障前缓存的提交许可。
                self._apply_demo_settings(True, False)
            if not self.demo_execution_port.enabled:
                return False
            if self.credential_store.submission_enabled(credentials):
                return True
        except DemoCredentialStoreError:
            self._invalidate_demo_credentials()
            return False
        self._apply_demo_settings(True, False)
        return False

    def _api_dispatch_allowed(self) -> bool:
        # 即使本机保存过提交许可，API 待命期间也禁止直接调用适配器发送订单或撤单。
        return (
            self._check_demo_permission()
            and self.demo_execution is not None
            and self.demo_execution.service is not None
            and not self.demo_execution.service.blocked()
            and self.demo_execution.blocker is None
        )

    def _apply_demo_settings(self, read: bool, submit: bool) -> None:
        """先撤销旧适配器，再按当前账户接入待命服务。设置变更不会启动调度。"""
        assert self.config is not None
        credentials = self._demo_credentials
        self._detach_demo_execution()
        if submit and read and credentials is not None:
            self.demo_execution_port = BinanceDemoExecutionPort(
                credentials.api_key, credentials.api_secret, enabled=True,
                permission_check=(
                    self._api_dispatch_allowed if self._started else self._check_demo_permission
                ),
            )
        else:
            self.demo_execution_port = BinanceDemoExecutionPort()
        if self._started and read and credentials is not None:
            self.demo_execution = DemoExecutionRuntime(
                self.demo_workflow_dir, credentials.api_key, self.demo_execution_port,
            )
        if read:
            self._demo_credentials_unavailable = False
        self._demo_account_read_enabled = read
        self.config = replace(
            self.config,
            demo=DemoConfig(
                enabled=read,
                account_read_enabled=read,
                order_submission_enabled=self.demo_execution_port.enabled,
            ),
        )

    def demo_settings(self) -> dict[str, Any]:
        """Return non-secret Demo configuration for the settings screen."""
        assert self.credential_store is not None
        assert self.config is not None
        self._check_demo_permission()
        demo = self._runtime_status()["services"]["demo"]
        try:
            status = self.credential_store.status()
        except DemoCredentialStoreError as exc:
            if self._persisted_demo_read and self._demo_account_read_enabled:
                self._invalidate_demo_credentials()
            return {
                **_common("local_demo_settings"),
                "status": "unavailable",
                "configured": False,
                "api_key_masked": None,
                "storage": "unavailable",
                "enabled": False,
                "account_read_enabled": False,
                "order_submission_enabled": False,
                "execution_composed": False,
                "execution_ready": False,
                "execution_blocker": (
                    "demo_credentials_unavailable" if self._demo_credentials_unavailable else exc.code
                ),
                "endpoint": DEMO_BASE_URL,
                "reason": exc.code,
            }
        return {
            **_common("local_demo_settings"),
            "status": "configured" if status["configured"] else "not_configured",
            "configured": bool(status["configured"]),
            "api_key_masked": status["api_key_hint"],
            "storage": status["storage"],
            "enabled": self._demo_account_read_enabled,
            "account_read_enabled": self._demo_account_read_enabled,
            "order_submission_enabled": demo["order_submission_enabled"],
            "settings_revision": self._settings_revision,
            "execution_composed": demo["execution_composed"],
            "execution_ready": demo["execution_ready"],
            "execution_blocker": demo["reason"],
            "endpoint": DEMO_BASE_URL,
        }

    def configure_demo_settings(
        self,
        *,
        api_key: str = "",
        api_secret: str = "",
        enabled: bool = True,
        account_read_enabled: bool = True,
        order_submission_enabled: bool = False,
    ) -> dict[str, Any]:
        """Require a separate local opt-in for the previously saved Demo account."""
        flags = (enabled, account_read_enabled, order_submission_enabled)
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("demo_settings_boolean_fields_required")
        api_key = api_key.strip()
        api_secret = api_secret.strip()
        assert self.credential_store is not None
        if bool(api_key) != bool(api_secret):
            raise ValueError("api_key_and_api_secret_must_be_provided_together")
        if order_submission_enabled:
            if (
                api_key or not enabled or not account_read_enabled
                or not self._demo_account_read_enabled
                or self._demo_credentials is None
                or self.credential_store.load() != self._demo_credentials
                or self.credential_store.load_account_read_enabled() is not True
            ):
                raise ValueError("demo_submission_requires_saved_account_read")
            self.credential_store.save_submission_permission(self._demo_credentials)
            self._apply_demo_settings(True, True)
            return self.demo_settings()
        if account_read_enabled and not api_key and self._demo_credentials is None:
            raise ValueError("api_key_and_api_secret_required")
        # 在更换凭据或读取开关之前先断开旧账户。
        self._apply_demo_settings(False, False)
        self.credential_store.save_submission_permission(None)
        if api_key and api_secret:
            self.credential_store.save(api_key, api_secret)
            self._demo_credentials = DemoCredentials(api_key, api_secret)
        effective_enabled = bool(enabled and account_read_enabled and self._demo_credentials)
        self.credential_store.save_account_read_enabled(effective_enabled)
        self._persisted_demo_read = effective_enabled and self.credential_store.load() is not None
        self._demo_credentials_unavailable = False
        self._apply_demo_settings(effective_enabled, False)
        return self.demo_settings()

    async def test_demo_connection(self, *, api_key: str, api_secret: str) -> dict[str, Any]:
        """Validate Demo read credentials without saving or returning them."""
        api_key = api_key.strip()
        api_secret = api_secret.strip()
        if not api_key or not api_secret:
            raise ValueError("api_key_and_api_secret_required")
        client = BinanceAccountClient(
            BinanceAccountCredentials(api_key=api_key, api_secret=api_secret),
            enabled=True,
        )
        try:
            await client.account()
        except BinanceRequestError as exc:
            return {
                **_common("binance_usdm_demo"),
                "status": "unavailable",
                "connected": False,
                "account_readable": False,
                "reason": "demo_connection_rejected",
                "error_status": exc.status,
            }
        except Exception:
            return {
                **_common("binance_usdm_demo"),
                "status": "unavailable",
                "connected": False,
                "account_readable": False,
                "reason": "demo_connection_failed",
            }
        finally:
            await client.close()
        return {
            **_common("binance_usdm_demo"),
            "status": "ok",
            "connected": True,
            "account_readable": True,
            "history_reconciliation_safe": False,
            "reason": "account_endpoint_verified_history_not_checked",
        }

    def clear_demo_settings(self) -> dict[str, Any]:
        assert self.credential_store is not None
        self._apply_demo_settings(False, False)
        self.credential_store.delete()
        self._demo_credentials = None
        self._demo_credentials_unavailable = False
        self._persisted_demo_read = False
        return self.demo_settings()

    async def handle_demo_settings(
        self, action: str, payload: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        """Serve the local settings page contract without exposing secrets."""
        if action == "get":
            return self.demo_settings()
        values = dict(payload or {})
        if action == "test":
            api_key = str(values.get("api_key", "")).strip()
            api_secret = str(values.get("api_secret", ""))
            if not api_key and not api_secret and self._demo_credentials is not None:
                api_key = self._demo_credentials.api_key
                api_secret = self._demo_credentials.api_secret
            return await self.test_demo_connection(
                api_key=api_key,
                api_secret=api_secret,
            )
        if action != "save":
            raise ValueError("unsupported_demo_settings_action")
        if values.get("order_submission_enabled") is True:
            self._check_demo_permission()
            if values.get("settings_revision") != self._settings_revision:
                raise ValueError("demo_settings_changed_reload_required")
        return self.configure_demo_settings(
            api_key=str(values.get("api_key", "")),
            api_secret=str(values.get("api_secret", "")),
            enabled=values.get("enabled"),
            account_read_enabled=values.get("account_read_enabled"),
            order_submission_enabled=values.get("order_submission_enabled"),
        )

    async def _service(self, name: str) -> dict[str, Any] | None:
        callback = self.service_states.get(name)
        if callback is None:
            return None
        result = callback()
        if hasattr(result, "__await__"):
            result = await result
        if not isinstance(result, Mapping):
            return {
                **_common("runtime_service"),
                "status": "unknown",
                "reason": f"{name}_provider_contract_invalid",
            }
        return dict(result)

    async def _health(self) -> dict[str, Any]:
        assert self.market is not None
        assert self.config is not None
        market = dict(await self.market("health"))
        # 健康检查只读进程状态。设置页、模式页及提交入口仍需复核本机许可。
        status = self._runtime_status()
        status["services"]["demo"]["permission_rechecked"] = False
        runtime = {
            "status": status["status"],
            "connected": status["connected"],
            "can_trade": status["can_trade"],
            "blockers": list(status["blockers"]),
            "services": status["services"],
        }
        # A public market outage is the most useful top-level state for the
        # dashboard.  Runtime blockers remain visible under ``runtime``.
        if market.get("status") == "unavailable":
            overall = "unavailable"
        elif status["blockers"]:
            overall = "degraded"
        else:
            overall = str(market.get("status", "unknown"))
        market["status"] = overall
        market["runtime"] = runtime
        market["config_source"] = self.config.source
        return market

    @staticmethod
    def _account_failure(status: str, reason: str, error_status: int | None = None) -> dict[str, Any]:
        common = {**_common("binance_usdm_demo"), "status": status, "reason": reason}
        return {
            **common, "error_status": error_status, "account_id": None, "equity": None,
            "day_start_equity": None, "peak_equity": None, "currency": "USDT",
            "margin_mode": None, "positions": None, "account_reconciliation_complete": False,
            "reconciliation": {
                **common, "items": [], "allow_increase": False, "fresh": False,
                "account_reconciliation_complete": False, "history_reconciliation_safe": False,
                "issues": [reason], "protection": {"status": "unknown", "items": []},
            },
        }

    async def _demo_account(self) -> dict[str, Any]:
        """合并同一页面的并发读取。每次命中短缓存前也要确认账户和读取许可。"""
        self._check_demo_permission()
        credentials = self._demo_credentials
        if not self._demo_account_read_enabled or credentials is None:
            return self._account_failure("disabled", "demo_account_read_disabled")
        if not credentials.api_key.strip() or not credentials.api_secret.strip():
            return self._account_failure("blocked", "demo_credentials_missing")
        if self._account_cache is not None:
            now_ms = time.time_ns() // 1_000_000
            cached = self._account_cache
            if cached.valid_at(now_ms) and now_ms - cached.payload["as_of_ms"] < 5_000:
                return cached.payload
            self._account_cache = None
        revision = self._settings_revision
        # 创建和登记任务之间不让出事件循环。设置变化时会清除共享任务及其缓存。
        task = self._account_task
        if task is None or task.done():
            task = self._account_task = asyncio.create_task(
                self._read_demo_account(credentials, revision)
            )
        # 个别页面关闭不能取消同批其他请求；每个等待者返回前再检查账户。
        result = await asyncio.shield(task)
        self._check_demo_permission()
        if revision != self._settings_revision or not self._demo_account_read_enabled:
            return self._account_failure("disabled", "demo_account_changed")
        if isinstance(result, _AccountEvidence):
            # 共享任务结束后，调用方等待调度或复查许可期间也可能跨过止损截止时间。
            if not result.valid_at(time.time_ns() // 1_000_000):
                return self._account_failure("unknown", "account_snapshot_stale")
            return result.payload
        return result

    async def _read_demo_account(
        self, credentials: DemoCredentials, revision: str,
    ) -> _AccountEvidence | dict[str, Any]:
        if revision != self._settings_revision or not self._demo_account_read_enabled:
            return self._account_failure("disabled", "demo_account_changed")
        client = BinanceAccountClient(
            BinanceAccountCredentials(credentials.api_key, credentials.api_secret),
            enabled=True, include_checks=True,
        )
        try:
            async with asyncio.timeout(30):
                snapshot = await client.snapshot()
        except Exception as exc:
            return self._account_failure(
                "unavailable", "demo_account_read_failed",
                exc.status if isinstance(exc, BinanceRequestError) else None,
            )
        finally:
            await client.close()
        # 网络等待时可能更换了账户、撤销了读取许可或关闭了执行服务。
        self._check_demo_permission()
        if revision != self._settings_revision or not self._demo_account_read_enabled:
            return self._account_failure("disabled", "demo_account_changed")
        workflows = None
        if self.demo_execution and self.demo_execution.store:
            try:
                workflows = self.demo_execution.store.load_all()
            except (sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
                pass
        result = self._account_payload(snapshot)
        if self._started:
            now_ms = time.time_ns() // 1_000_000
            audit = reconcile_demo(snapshot, workflows, now_ms=now_ms)
            if not audit["fresh"]:
                return self._account_failure("unknown", "account_snapshot_stale")
            expires_at_ms = result["expires_at_ms"] = audit["expires_at_ms"]
            result["reconciliation"] = audit
            self._account_cache = _AccountEvidence(result, now_ms, expires_at_ms)
            return self._account_cache
        return result

    @staticmethod
    def _account_payload(snapshot) -> dict[str, Any]:
        # 账户 V3 可省略入场价和标记价，仅在持仓方向、模式和数量匹配时补充。
        risk = {(p.symbol, p.position_side, p.position_amount): p
                for p in getattr(snapshot, "risk_positions", None) or ()}
        def details(p):
            return risk.get((p.symbol, p.position_side, p.position_amount), p)

        positions = [
            {
                "symbol": position.symbol,
                "side": "long" if position.position_amount > 0 else "short",
                "quantity": abs(position.position_amount),
                "entry_price": details(position).entry_price,
                "mark_price": details(position).mark_price,
                "unrealized_pnl": position.unrealized_pnl,
                "leverage": position.leverage,
                "isolated": position.isolated,
            }
            for position in snapshot.positions
            if position.position_amount != 0
        ]
        equity = snapshot.wallet_balance + snapshot.total_unrealized_pnl
        return {
            **_common("binance_usdm_demo"),
            "as_of_ms": snapshot.fetched_at_ms,
            "status": "partial",
            "account_id": "binance_usdm_demo",
            "equity": equity,
            "day_start_equity": None,
            "peak_equity": None,
            "available_balance": snapshot.available_balance,
            "currency": "USDT",
            "margin_mode": (
                "isolated"
                if positions and all(item["isolated"] is True for item in positions)
                else None
            ),
            "positions": positions,
            "open_orders": [
                {
                    "symbol": order.symbol,
                    "order_id": order.order_id,
                    "client_order_id": order.client_order_id,
                    "status": order.status,
                    "side": order.side,
                    "type": order.order_type,
                    "quantity": order.orig_qty,
                    "executed_quantity": order.executed_qty,
                    "average_price": order.avg_price,
                    "reduce_only": order.reduce_only,
                    "updated_at_ms": order.update_time_ms,
                }
                for order in snapshot.open_orders
            ],
            "fills": [
                {
                    "symbol": fill.symbol,
                    "trade_id": fill.trade_id,
                    "order_id": fill.order_id,
                    "side": fill.side,
                    "price": fill.price,
                    "quantity": fill.quantity,
                    "fee": fill.commission,
                    "fee_asset": fill.commission_asset,
                    "realized_pnl": fill.realized_pnl,
                    "occurred_at_ms": fill.time_ms,
                }
                for fill in snapshot.fills
            ],
            "income": [
                {
                    "symbol": income.symbol,
                    "type": income.income_type,
                    "amount": income.income,
                    "asset": income.asset,
                    "occurred_at_ms": income.time_ms,
                    "transaction_id": income.transaction_id,
                }
                for income in snapshot.income
            ],
            "fill_query_symbols": list(snapshot.fill_symbols),
            "fill_query_scope": "requested_symbols_open_orders_and_nonzero_positions",
            "income_history_limit": 1000,
            "fills_truncated": snapshot.fills_truncated,
            "income_truncated": snapshot.income_truncated,
            "history_page_truncated": snapshot.fills_truncated or snapshot.income_truncated,
            "history_reconciliation_safe": False,
            "account_reconciliation_complete": False,
            "reason": (
                "account_history_truncated"
                if snapshot.fills_truncated or snapshot.income_truncated
                else "day_start_and_peak_equity_not_persisted"
            ),
        }

    async def __call__(self, name: str) -> Mapping[str, Any]:
        assert self.config is not None
        assert self.market is not None

        if name == "health":
            return await self._health()
        if name in {"universe", "signals"}:
            return await self.market(name)
        if name in {"account", "portfolio"}:
            supplied = await self._service(name)
            if supplied is not None:
                return supplied
            if name == "account" and self.config.demo.account_read_enabled:
                return await self._demo_account()
            return {
                **_common(),
                "status": "unknown",
                "reason": "account_provider_not_configured",
                "account_id": None,
                "equity": None,
                "day_start_equity": None,
                "peak_equity": None,
                "currency": "USDT",
                "margin_mode": None,
                "positions": None,
                "long_notional": None,
                "short_notional": None,
                "gross_notional": None,
                "targets": [],
            }
        supplied = await self._service(name)
        if supplied is not None:
            return supplied

        account = None
        if (self._started and self.config.demo.account_read_enabled
                and name in {"reconciliation", "risk", "orders", "fills", "fees"}):
            account = await self._demo_account()
            audit = account["reconciliation"]
            if name == "reconciliation":
                return audit
            if name in {"orders", "fills", "fees"}:
                if (
                    name == "fills"
                    and account.get("status") in {"ok", "partial"}
                    and not account.get("fill_query_symbols")
                ):
                    return {
                        **_common(account["source"]),
                        "as_of_ms": account["as_of_ms"],
                        "status": "unknown",
                        "items": [],
                        "scope": account.get("fill_query_scope"),
                        "history_reconciliation_safe": False,
                        "history_page_truncated": account.get("history_page_truncated"),
                        "reason": "fill_query_scope_empty",
                    }
                field_name = {"orders": "open_orders", "fills": "fills", "fees": "income"}[name]
                return {
                    **_common(account["source"]), "as_of_ms": account["as_of_ms"],
                    "status": account["status"], "items": account.get(field_name, []),
                    "scope": {"orders": "regular_open_orders", "fees": "recent_income",
                              "fills": account.get("fill_query_scope")}[name],
                    "history_reconciliation_safe": False,
                    "history_page_truncated": account.get("history_page_truncated"),
                    "reason": account.get("reason"),
                }

        if name == "risk":
            reasons = ["account_reconciliation_unknown"]
            protection = {"status": "unknown", "items": []}
            if account is None or account.get("equity") is None:
                reasons.append("account_equity_unknown")
            if account is not None:
                audit = account["reconciliation"]
                reasons = (["account_reconciliation_" + audit["status"]]
                           if audit["fresh"] else reasons)
                protection = audit["protection"]
                if protection["status"] not in {"covered", "not_applicable"}:
                    reasons.append("protection_" + protection["status"])
            return {
                **_common(account["source"] if account else "runtime_config"),
                "as_of_ms": account["as_of_ms"] if account else None,
                "expires_at_ms": account.get("expires_at_ms") if account else None,
                "status": "reduce_only", "mode": "reduce_only", "allow_increase": False,
                "reasons": reasons, "daily_loss": None, "drawdown": None,
                "cancel_opening_orders": True, "maintain_protection": True,
                "protection": protection,
            }

        if name == "strategies":
            strategy = self.config.strategy
            return {
                **_common(),
                "status": "configured_not_running",
                "items": [
                    {
                        "id": "cross_sectional_momentum_v1",
                        "state": "configured_not_running",
                        "rebalance_interval_minutes": strategy.rebalance_interval_minutes,
                        "universe_size": strategy.universe_size,
                        "long_target_count": strategy.long_target_count,
                        "short_target_count": strategy.short_target_count,
                        "momentum_timeframes": list(strategy.momentum_timeframes),
                    }
                ],
                "reason": "strategy_scheduler_not_started",
            }
        if name == "runs":
            return {
                **_common(),
                "status": "not_started",
                "items": [],
                "reason": "strategy_scheduler_not_started",
            }
        if name == "modes":
            self._check_demo_permission()
            demo = self._runtime_status()["services"]["demo"]
            return {
                **_common(),
                "status": "ready_read_only",
                "items": [
                    {
                        "mode": "paper",
                        "enabled": self.config.paper.enabled,
                        "state": "disabled" if not self.config.paper.enabled else "blocked",
                        "orders_sent": False,
                    },
                    {
                        "mode": "demo",
                        "enabled": self.config.demo.enabled,
                        "state": (
                            "blocked" if demo["state"] == "read_only_account_reader"
                            else demo["state"]
                        ),
                        "account_read_enabled": self.config.demo.account_read_enabled,
                        "order_submission_enabled": demo["order_submission_enabled"],
                        "execution_composed": demo["execution_composed"],
                        "execution_ready": demo["execution_ready"],
                        "execution_blocker": demo["reason"],
                        "orders_sent": False,
                    },
                    {"mode": "live", "enabled": False, "state": "disabled", "orders_sent": False},
                ],
            }
        return {
            **_common(),
            "status": "not_configured",
            "items": [],
            "reason": "account_provider_not_configured",
        }


__all__ = ["RuntimeReadinessProvider", "ServiceState"]
