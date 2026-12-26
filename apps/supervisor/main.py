"""Fail-closed supervisor status for the new runtime."""
from __future__ import annotations

import argparse
import json
import time
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from apps.config import ConfigError, RuntimeConfig, load_config

if TYPE_CHECKING:
    from apps.execution.demo import DemoExecutionRuntime


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def build_status(
    config: RuntimeConfig,
    *,
    demo_execution: DemoExecutionRuntime | None = None,
    demo_credentials_unavailable: bool = False,
) -> dict[str, Any]:
    """仅由持有服务实例的进程报告接入状态。配置检查不能推断执行就绪。"""
    blocked = []
    demo_state = "disabled"
    demo_blocker = None
    composed = False
    if demo_credentials_unavailable:
        demo_state = "blocked"
        demo_blocker = "demo_credentials_unavailable"
    elif config.demo.enabled:
        demo_state = "read_only_account_reader" if config.demo.account_read_enabled else "blocked"
        demo_blocker = "demo_execution_not_composed"
        if config.demo.account_read_enabled and demo_execution is not None:
            composed = demo_execution.service is not None
            demo_blocker = demo_execution.blocker
            demo_state = "blocked" if demo_blocker else "standby"
    if demo_blocker:
        blocked.append(demo_blocker)
    if config.reconciliation.enabled:
        blocked.append("account_reconciliation_not_composed")

    return {
        "status": "blocked" if blocked else "idle",
        "source": "local_configuration",
        "connected": False,
        "can_trade": False,
        "config_source": config.source,
        "services": {
            "market_data": {
                "state": "not_started" if config.market_data.enabled else "disabled",
                "connected": False,
                "venue": config.market_data.venue,
                "data_source": "binance_public_api",
            },
            "strategy": {
                "state": "not_started",
                "rebalance_interval_minutes": config.strategy.rebalance_interval_minutes,
            },
            "paper": {
                "state": "composed_not_running" if config.paper.enabled else "disabled",
                "enabled": config.paper.enabled,
                "reason": "paper_cycle_not_running" if config.paper.enabled else None,
            },
            "demo": {
                "state": demo_state,
                "enabled": config.demo.enabled,
                "account_read_enabled": config.demo.account_read_enabled,
                "order_submission_enabled": (
                    config.demo.enabled and config.demo.account_read_enabled
                    and config.demo.order_submission_enabled
                ),
                "execution_composed": composed,
                "execution_ready": False,
                "reason": demo_blocker or ("demo_execution_standby" if composed else None),
            },
            "reconciliation": {
                "state": "blocked" if config.reconciliation.enabled else "disabled",
                "enabled": config.reconciliation.enabled,
                "reason": "account_reconciliation_not_composed"
                if config.reconciliation.enabled else None,
            },
        },
        "blockers": blocked,
    }


def _print_status(config: RuntimeConfig) -> None:
    print(json.dumps(_json_value(build_status(config)), ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show or monitor new runtime service state")
    parser.add_argument("--config", type=Path, help="TOML config path. Defaults to config.toml or safe defaults.")
    parser.add_argument("--watch", action="store_true", help="Refresh local configuration status every 15 seconds")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if not args.watch:
        _print_status(config)
        return 0 if not build_status(config)["blockers"] else 2

    try:
        while True:
            try:
                config = load_config(args.config)
            except ConfigError as exc:
                print(json.dumps({"status": "invalid_config", "error": str(exc)}, ensure_ascii=False))
                time.sleep(15)
                continue
            _print_status(config)
            time.sleep(15)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
