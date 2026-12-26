"""Explicit paper trading commands using a local ledger and public data only."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from apps.config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or start the paper trading runtime")
    parser.add_argument("--config", type=Path, help="TOML config path")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true")
    modes.add_argument("--watch", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if not config.paper.enabled:
        result = {"status": "disabled", "enabled": False, "orders_sent": False}
        exit_code = 2 if args.once or args.watch else 0
    elif args.once or args.watch:
        from apps.orchestrator.runtime import schedule
        from apps.paper.runtime import paper_cycle

        if args.watch:
            return asyncio.run(schedule(lambda: paper_cycle(config), config.strategy.rebalance_interval_minutes * 60))
        result = asyncio.run(paper_cycle(config))
        exit_code = 0 if result["status"] in {"completed", "duplicate"} else 2
    else:
        result = {
            "status": "blocked",
            "enabled": True,
            "orders_sent": False,
            "reason": "paper_cycle_not_requested",
        }
        exit_code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
