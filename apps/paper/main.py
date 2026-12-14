"""Paper runtime gate. Execution stays unavailable until composed with real services."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from apps.config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or start the paper trading runtime")
    parser.add_argument("--config", type=Path, help="TOML config path")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if not config.paper.enabled:
        result = {"status": "disabled", "enabled": False, "orders_sent": False}
        exit_code = 0
    else:
        result = {
            "status": "blocked",
            "enabled": True,
            "orders_sent": False,
            "reason": "paper_engine_not_composed",
        }
        exit_code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
