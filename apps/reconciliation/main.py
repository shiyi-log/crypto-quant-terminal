"""Read-only reconciliation gate. No private exchange client is configured here."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from apps.config import ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect account reconciliation readiness")
    parser.add_argument("--config", type=Path, help="TOML config path")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        parser.error(str(exc))

    if not config.reconciliation.enabled:
        result = {
            "status": "not_configured",
            "enabled": False,
            "source": None,
            "account_data": None,
            "orders_sent": False,
        }
        exit_code = 0
    else:
        result = {
            "status": "blocked",
            "enabled": True,
            "source": None,
            "account_data": None,
            "orders_sent": False,
            "reason": "account_reconciliation_not_composed",
        }
        exit_code = 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
