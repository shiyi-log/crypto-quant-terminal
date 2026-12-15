"""Exercise the SQLite backup and restore CLI against isolated local databases."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "backup_restore.py"


def run_cli(command: str, source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), command, str(source), str(destination)],
        capture_output=True,
        text=True,
        timeout=10,
    )


def standalone_fills(path: Path) -> list[tuple[int]]:
    # Ignore any WAL so the assertion checks only the published file.
    with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return connection.execute("SELECT id FROM fills ORDER BY id").fetchall()


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_live_wal_snapshot_captures_only_committed_fills(tmp_path: Path, command: str) -> None:
    source = tmp_path / "交易 #1?.sqlite3"
    destination = tmp_path / "archive" / "paper.sqlite3"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE fills (id INTEGER PRIMARY KEY)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO fills VALUES (1)")
        writer.commit()
        writer.execute("INSERT INTO fills VALUES (2)")
        assert standalone_fills(source) == []

        result = run_cli(command, source, destination)
        assert result.returncode == 0, result.stderr
        writer.commit()
        assert standalone_fills(destination) == [(1,)]
        assert writer.execute("SELECT id FROM fills ORDER BY id").fetchall() == [(1,), (2,)]

    if command == "backup":
        restored = tmp_path / "restored.sqlite3"
        result = run_cli("restore", destination, restored)
        assert result.returncode == 0, result.stderr
        assert standalone_fills(restored) == [(1,)]


@pytest.mark.parametrize("command", ["backup", "restore"])
@pytest.mark.parametrize("obstacle", ["existing", "dangling_link", "-wal", "-shm", "-journal"])
def test_refuses_occupied_destination(tmp_path: Path, command: str, obstacle: str) -> None:
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("CREATE TABLE fills (id INTEGER PRIMARY KEY)")
    destination = tmp_path / "target.db"
    occupant = destination
    if obstacle == "dangling_link":
        destination.symlink_to(tmp_path / "unrelated.db")
    else:
        if obstacle != "existing":
            occupant = tmp_path / f"target.db{obstacle}"
        occupant.write_bytes(b"preserve me")

    result = run_cli(command, source, destination)
    assert result.returncode != 0
    assert "_verified=" not in result.stdout
    if obstacle == "dangling_link":
        assert destination.is_symlink() and not destination.exists()
    else:
        assert occupant.read_bytes() == b"preserve me"
        assert destination.exists() == (obstacle == "existing")
    assert standalone_fills(source) == []


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_rejects_invalid_input_without_publishing_a_file(tmp_path: Path, command: str) -> None:
    source = tmp_path / "source.db"
    destination = tmp_path / "target.db"
    assert run_cli(command, source, destination).returncode != 0
    assert not source.exists() and not destination.exists()
    source.write_bytes(b"not a database")
    assert run_cli(command, source, destination).returncode != 0
    assert not destination.exists()


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_refuses_source_and_its_sqlite_sidecars(tmp_path: Path, command: str) -> None:
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("CREATE TABLE fills (id INTEGER PRIMARY KEY)")
    assert run_cli(command, source, source).returncode != 0
    wal = tmp_path / "source.db-wal"
    assert run_cli(command, source, wal).returncode != 0
    assert not wal.exists()
    assert standalone_fills(source) == []
