#!/usr/bin/env python3
"""Non-destructive SQLite paper-ledger backup and restore rehearsal.

The restore command writes only to the explicitly supplied destination. It
never replaces the source ledger and runs SQLite integrity checks on both
files. PostgreSQL production backups are documented separately and use
``pg_dump``/``pg_restore`` with the injected ``DATABASE_URL``.
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
from pathlib import Path


def integrity(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        result = connection.execute("PRAGMA integrity_check").fetchone()
    if result != ("ok",):
        raise RuntimeError(f"SQLite integrity check failed for {path}: {result}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("source", type=Path)
    backup.add_argument("destination", type=Path)
    restore = sub.add_parser("restore")
    restore.add_argument("backup", type=Path)
    restore.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command == "backup":
        source = args.source.resolve()
        destination = args.destination.resolve()
        if not source.is_file():
            parser.error(f"source does not exist: {source}")
        if source == destination:
            parser.error("backup destination must differ from source")
        integrity(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        integrity(destination)
        print(f"backup_verified={destination}")
        return 0

    backup_path = args.backup.resolve()
    destination = args.destination.resolve()
    if not backup_path.is_file():
        parser.error(f"backup does not exist: {backup_path}")
    if backup_path == destination:
        parser.error("restore destination must differ from backup")
    integrity(backup_path)
    if destination.exists():
        parser.error(f"restore destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_path, destination)
    integrity(destination)
    print(f"restore_verified={destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
