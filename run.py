"""Command-line entry point for the new, isolated runtime."""
from __future__ import annotations

import argparse
import json
import os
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
        ("paper", "Inspect or run paper-only automatic rebalancing"),
        ("reconcile", "Inspect account reconciliation readiness"),
        ("cycle", "Run one real-market dry-run strategy cycle"),
        ("scheduler", "Run the real-market dry-run scheduler every 15 minutes"),
        ("demo-account", "Read a configured Binance Demo account without placing orders"),
        ("api", "Run the read-only HTTP API"),
    ):
        child = subparsers.add_parser(name, help=description, description=description)
        child.add_argument("--config", type=Path, help="TOML config path")
        if name == "paper":
            modes = child.add_mutually_exclusive_group()
            modes.add_argument("--once", action="store_true")
            modes.add_argument("--watch", action="store_true")
        if name == "supervisor":
            child.add_argument("--watch", action="store_true", help="Refresh status every 15 seconds")
        if name == "api":
            child.add_argument("--host", default="127.0.0.1")
            child.add_argument("--port", type=int, default=8892)
    backfill = subparsers.add_parser("backfill", help="Preview or fill closed Binance USD-M history")
    backfill.add_argument("--config", type=Path, help="TOML config path")
    backfill.add_argument("--directory", type=Path, default=Path("research_data/binance_usdm"))
    backfill.add_argument("--days", type=int, help="Days per timeframe (default 30)")
    backfill.add_argument("--resume", action="store_true", help="Reuse saved symbols and cutoff")
    backfill.add_argument("--apply", action="store_true", help="Write only missing observations")
    research = subparsers.add_parser(
        "research", help="Evaluate a real archived daily return dataset"
    )
    research.add_argument("archive", type=Path)
    research.add_argument("--config", type=Path, help="TOML config path")
    research.add_argument("--t0-ms", type=int)
    research.add_argument("--strategy-manifest", type=Path, help="frozen strategy identity JSON")
    research.add_argument("--candidate-manifest", type=Path, help="pre-registered candidate search JSON")
    research.add_argument("--cost-manifest", type=Path, help="auditable fill and funding ledger JSON")
    research.add_argument("--candidate-count", type=int, required=True)
    research.add_argument("--seed", type=int, default=0)
    research.add_argument("--resamples", type=int, default=20_000)
    research.add_argument("--output", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if args.command == "backfill":
        import asyncio
        import sqlite3

        import aiohttp

        from apps.collector.backfill import BackfillTransport, backfill_market
        from apps.collector.service import DAY_MS, DEFAULT_MIN_LISTING_AGE_MS
        from packages.market_data.binance import (
            BinanceUsdMSource, PublicDataUnavailable,
        )

        if not config.market_data.enabled:
            parser.error("market data disabled")
        if args.days is not None and (args.days <= 0 or args.resume):
            parser.error("--days must be positive and cannot be combined with --resume")

        async def collect_history():
            age = config.strategy.minimum_listing_age_days
            async with BackfillTransport(
                base_url=config.market_data.http_base_url,
                timeout_seconds=config.market_data.request_timeout_seconds,
            ) as transport:
                return await backfill_market(
                    BinanceUsdMSource(transport), directory=args.directory,
                    days=args.days or 30, limit=config.strategy.universe_size,
                    min_age=age * DAY_MS if age else DEFAULT_MIN_LISTING_AGE_MS,
                    apply=args.apply, resume=args.resume,
                )

        try:
            report = asyncio.run(collect_history())
        except (ValueError, KeyError, OSError, sqlite3.Error, aiohttp.ClientError,
                PublicDataUnavailable) as exc:
            parser.error(str(exc) or type(exc).__name__)
        summary = {k: v for k, v in report.items() if k not in ("coverage", "funding_verified_symbols")}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if report["status"] in ("preview", "complete") else 2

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

        forwarded = ["--config", str(args.config)] if args.config else []
        if args.once or args.watch:
            forwarded.append("--once" if args.once else "--watch")
        return paper_main(forwarded)

    if args.command == "reconcile":
        from apps.reconciliation.main import main as reconciliation_main

        return reconciliation_main(["--config", str(args.config)] if args.config else [])

    if args.command == "cycle":
        import asyncio

        from apps.orchestrator.runtime import run_dry_cycle

        payload, exit_code = asyncio.run(run_dry_cycle(config))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code

    if args.command == "scheduler":
        import asyncio

        from apps.orchestrator.runtime import run_dry_scheduler

        try:
            return asyncio.run(run_dry_scheduler(config))
        except KeyboardInterrupt:
            return 0

    if args.command == "demo-account":
        import asyncio

        from apps.api.runtime_provider import RuntimeReadinessProvider

        payload = asyncio.run(RuntimeReadinessProvider(config=config)("account"))
        print(json.dumps(_json_value(dict(payload)), ensure_ascii=False, indent=2))
        return 0 if payload.get("status") == "partial" else 2

    if args.command == "research":
        from apps.research.runner import main as research_main

        forwarded = [str(args.archive)]
        if args.t0_ms is not None:
            forwarded.extend(["--t0-ms", str(args.t0_ms)])
        if args.strategy_manifest is not None:
            forwarded.extend(["--strategy-manifest", str(args.strategy_manifest)])
        if args.candidate_manifest is not None:
            forwarded.extend(["--candidate-manifest", str(args.candidate_manifest)])
        if args.cost_manifest is not None:
            forwarded.extend(["--cost-manifest", str(args.cost_manifest)])
        forwarded.extend(["--candidate-count", str(args.candidate_count)])
        forwarded.extend(["--seed", str(args.seed), "--resamples", str(args.resamples)])
        if args.output is not None:
            forwarded.extend(["--output", str(args.output)])
        return research_main(forwarded)

    if args.command == "api":
        # apps.api 在导入时创建服务，必须先传入命令行选中的配置。
        if args.config is not None:
            os.environ["QUANT_CONFIG_FILE"] = str(args.config.resolve())
        from apps.api.server import main as api_main

        return api_main(["--host", args.host, "--port", str(args.port)])

    parser.error(f"unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
