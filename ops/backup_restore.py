#!/usr/bin/env python3
"""Non-destructive SQLite paper-ledger backup and restore rehearsal.

Both commands publish a verified, standalone snapshot at a new destination.
PostgreSQL production backups are documented separately and use
``pg_dump``/``pg_restore`` with the injected ``DATABASE_URL``.
"""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

SIDECARS = ("-wal", "-shm", "-journal")


def integrity(connection: sqlite3.Connection, path: Path) -> None:
    result = connection.execute("PRAGMA integrity_check").fetchone()
    if result != ("ok",):
        raise RuntimeError(f"SQLite integrity check failed for {path}: {result}")


def snapshot(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(f"source does not exist: {source}")
    if destination.name.lower().endswith(SIDECARS):
        raise ValueError(f"destination is a SQLite sidecar path: {destination}")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"destination already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "snapshot.sqlite3"
        staged.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as reader:
            # Pin the checked read snapshot, including all committed WAL frames.
            reader.execute("BEGIN")
            integrity(reader, source)
            with closing(sqlite3.connect(staged)) as writer:
                reader.backup(writer)
                writer.execute("PRAGMA journal_mode=DELETE")

        # Verify the file in isolation before making it visible to readers.
        with closing(sqlite3.connect(f"{staged.as_uri()}?immutable=1", uri=True)) as check:
            integrity(check, staged)
        for suffix in SIDECARS:
            sidecar = destination.with_name(destination.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                raise FileExistsError(f"destination has a SQLite sidecar: {sidecar}")
        # Same-filesystem link publishes atomically and never replaces a racing writer.
        destination.hardlink_to(staged)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, input_name in (("backup", "source"), ("restore", "backup")):
        operation = sub.add_parser(command)
        operation.add_argument("source", metavar=input_name, type=Path)
        operation.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        source = args.source.resolve()
        destination = args.destination.parent.resolve() / args.destination.name
        snapshot(source, destination)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(f"{args.command}_verified={destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
