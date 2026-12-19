#!/usr/bin/env python3
"""Daily UTC forward-paper scheduler. Never dispatches exchange orders."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import os
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/r11_forward_paper_t032_verified"
LOG = OUT / "logs" / "watchdog.log"
RUNNER_LOG = OUT / "logs" / "runner.log"
UTC = timezone.utc
WINDOW = timedelta(minutes=5)


def next_run(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def log(message: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as stream:
        stream.write(f"{datetime.now(UTC).isoformat()} {message}\n")


def run_forward_job() -> int:
    RUNNER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with RUNNER_LOG.open("a") as stream:
        print(datetime.now(UTC).isoformat(), "starting paper runner", file=stream, flush=True)
        # Use normal system DNS. Never route requests to a hard-coded CDN address.
        return subprocess.run(
            [str(ROOT / ".venv/bin/python"), str(ROOT / "tools/run_r11_forward_paper_t032.py"),
             "--output", str(OUT), "--daily", "--record-entry"],
            cwd=ROOT, env=os.environ.copy(), check=False, timeout=240,
            stdout=stream, stderr=stream,
        ).returncode


@contextmanager
def scheduler_lock(output: Path):
    """Yield whether this process owns the scheduler for one output book."""
    lock_root = Path(tempfile.gettempdir()) / "quant_r11_forward_watchdog_locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    lock_key = hashlib.sha256(str(output.resolve()).encode()).hexdigest()
    handle = (lock_root / f"{lock_key}.lock").open("a+")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def _run_scheduler() -> int:
    now = datetime.now(UTC)
    target = next_run(now) - timedelta(days=1)
    if now >= target + WINDOW:
        target += timedelta(days=1)
    while True:
        log(f"sleeping until {target.isoformat()}")
        while (remaining := (target - datetime.now(UTC)).total_seconds()) > 0:
            time.sleep(min(60.0, remaining))
        for attempt in range(1, 7):
            if datetime.now(UTC) >= target + WINDOW:
                log(f"missed boundary {target.isoformat()}")
                break
            try:
                rc = run_forward_job()
            except (OSError, subprocess.TimeoutExpired) as exc:
                log(f"attempt {attempt} {type(exc).__name__}: {exc}")
                rc = -1
            log(f"boundary={target.isoformat()} attempt={attempt} rc={rc}")
            if rc == 0:
                break
            left = (target + WINDOW - datetime.now(UTC)).total_seconds()
            if attempt < 6 and left > 1:
                time.sleep(min(10 * 2 ** (attempt - 1), 90, left - 1))
        target = next_run(datetime.now(UTC))


def main() -> int:
    with scheduler_lock(OUT) as acquired:
        if not acquired:
            log("scheduler already active; exiting")
            return 0
        return _run_scheduler()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUT)
    OUT = parser.parse_args().output.resolve()
    LOG = OUT / "logs" / "watchdog.log"
    RUNNER_LOG = OUT / "logs" / "runner.log"
    raise SystemExit(main())
