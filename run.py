"""Command-line entry point for the new, isolated runtime."""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from apps.config import ConfigError, load_config


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="New Quant Terminal runtime")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name, description in (
        ("config-check", "Validate the local TOML configuration"),
        ("status", "Show local service readiness without connecting to external services"),
        ("supervisor", "Show or monitor local runtime readiness"),
        ("paper", "Inspect paper runtime readiness"),
        ("reconcile", "Inspect account reconciliation readiness"),
        ("api", "Run the read-only HTTP API"),
    ):
        child = subparsers.add_parser(name, help=description, description=description)
        child.add_argument("--config", type=Path, help="TOML config path")
        if name == "supervisor":
            child.add_argument("--watch", action="store_true", help="Refresh status every 15 seconds")
        if name == "api":
            child.add_argument("--host", default="127.0.0.1")
            child.add_argument("--port", type=int, default=8892)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if args.command == "config-check":
        result = {"valid": True, "config": asdict(config)}
        print(json.dumps(_json_value(result), ensure_ascii=False, indent=2))
        return 0

    if args.command in ("status", "supervisor"):
        from apps.supervisor.main import build_status, main as supervisor_main

        if args.command == "status":
            status = build_status(config)
            print(json.dumps(_json_value(status), ensure_ascii=False, indent=2))
            return 0 if not status["blockers"] else 2
        forwarded = ["--config", str(args.config)] if args.config else []
        if args.watch:
            forwarded.append("--watch")
        return supervisor_main(forwarded)

    if args.command == "paper":
        from apps.paper.main import main as paper_main

        return paper_main(["--config", str(args.config)] if args.config else [])

    if args.command == "reconcile":
        from apps.reconciliation.main import main as reconciliation_main

        return reconciliation_main(["--config", str(args.config)] if args.config else [])

    if args.command == "api":
        from apps.api.server import main as api_main

        return api_main(["--host", args.host, "--port", str(args.port)])

    parser.error(f"unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
