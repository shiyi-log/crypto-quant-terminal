#!/usr/bin/env python3
"""Run the R11 forward-paper job daily at 08:00 Asia/Shanghai (00:00 UTC)."""
from __future__ import annotations
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.research.r11_paths import require_resume_state, runtime_root  # noqa: E402
from core.runtime.runtime_config import load_environment  # noqa: E402


def next_run(now: datetime) -> datetime:
    target = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target
def main() -> int:
    load_environment(ROOT)
    output = runtime_root()
    log = output / "logs" / "watchdog.log"
    try:
        require_resume_state(output)
        log.parent.mkdir(exist_ok=True)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    while True:
        now = datetime.now().astimezone()
        target = next_run(now)
        with log.open("a") as fh:
            fh.write(f"{now.isoformat()} sleeping until {target.isoformat()}\n")
        time.sleep(max(1.0, (target - now).total_seconds()))
        # macOS sleep can return a few hundred ms early.  The runner keys the
        # DVOL observation to the UTC-day boundary, so a pre-boundary wake
        # would record the previous day and fail as unknown.
        while datetime.now().astimezone() < target:
            time.sleep(0.05)
        with log.open("a") as fh:
            fh.write(f"{datetime.now().astimezone().isoformat()} running forward job\n")
        for attempt in range(1, 7):
            try:
                env = os.environ.copy()
                env["NO_PROXY"] = "*"
                env["no_proxy"] = "*"
                env["PYTHONPATH"] = str(ROOT / "tools/deribit_dns_fix") + ":" + env.get("PYTHONPATH", "")
                rc = subprocess.run([sys.executable, "-m", "tools.run_r11_forward_paper_t032",
                                     "--output", str(output), "--daily", "--record-entry"],
                                    cwd=ROOT, env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
            except Exception as exc:  # noqa: BLE001
                rc = -1
                with log.open("a") as fh:
                    fh.write(f"attempt {attempt} error: {exc}\n")
            if rc == 0:
                break
            with log.open("a") as fh:
                fh.write(f"attempt {attempt} failed rc={rc}; retry in 120s\n")
            time.sleep(120)
        time.sleep(120)
if __name__ == "__main__":
    raise SystemExit(main())
