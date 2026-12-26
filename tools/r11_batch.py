"""Publish the two R11 books together, replaying interrupted renames on restart."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


DRY_RUN_PREFIXES = ("dryrun_", "conditional_dryrun_", "unconditional_dryrun_")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _publish(output: Path, *, dry_run: bool) -> None:
    pending = output / ".pending"
    if not pending.exists():
        return
    files = json.loads((pending / "batch.json").read_text())
    if not isinstance(files, dict) or not files:
        raise RuntimeError("invalid pending forward-paper batch")
    if dry_run and not all(name.startswith(DRY_RUN_PREFIXES) for name in files):
        raise RuntimeError("pending daily batch requires recovery before a dry run")
    for name, expected in files.items():
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise RuntimeError("invalid forward-paper batch path")
        source = pending / "files" / name
        target = output / name
        if _digest(source if source.exists() else target) != expected:
            raise RuntimeError(f"damaged forward-paper batch: {name}")
    for name in sorted(files, key=lambda n: (n == "manifest.json", n == "REPORT.json", n)):
        source = pending / "files" / name
        if source.exists():
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
    # Consume the commit marker before removing the empty staging directory.
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        os.replace(pending, Path(tmp) / "done")


@contextmanager
def locked(output: Path, *, dry_run: bool = False):
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".t032.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _publish(output, dry_run=dry_run)
        yield


@contextmanager
def batch(output: Path, dry_run: bool):
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=output) as tmp:
        workspace = Path(tmp) / "batch"
        stage = workspace / "files"
        stage.mkdir(parents=True)
        for prefix in ("conditional_", "unconditional_"):
            for suffix in ("ledger_events.jsonl", "snapshots.jsonl", "api_requests.jsonl",
                           "equity_state.json", "equity_daily.jsonl", "REPORT.json"):
                path = output / (prefix + ("dryrun_" if dry_run else "") + suffix)
                if path.exists():
                    shutil.copyfile(path, stage / path.name)
        for name in ("conditional_dvol_history.jsonl", "forward_gaps.jsonl"):
            if (output / name).exists():
                shutil.copyfile(output / name, stage / name)
        yield stage
        files = {}
        for path in stage.rglob("*"):
            if not path.is_file():
                continue
            name = str(path.relative_to(stage))
            if dry_run and not name.startswith(DRY_RUN_PREFIXES):
                continue
            files[name] = _digest(path)
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        with (workspace / "batch.json").open("w") as journal:
            json.dump(files, journal)
            journal.flush()
            os.fsync(journal.fileno())
        os.replace(workspace, output / ".pending")
        _publish(output, dry_run=dry_run)
