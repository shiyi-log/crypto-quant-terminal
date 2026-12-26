#!/usr/bin/env python3
"""T032 daily conditional R11 forward-paper orchestrator.

The conditional and unconditional tracks share the read-only public quote cache
but keep independent ledgers, positions, equity state, and daily reports. No
order or hedge endpoint is called.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import subprocess
import shlex
import plistlib
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.audit_r11 import audit, RUN_ID  # noqa: E402
from tools import r11_batch  # noqa: E402
from tools import run_r11_forward_paper_t027 as runner  # noqa: E402
from tools.run_r11_forward_paper import DAILY_WINDOW_MS, require_fresh_quote_timestamp  # noqa: E402
from tools.run_r11_forward_paper_t027 import (  # noqa: E402
    DAY_MS,
    INITIAL_EQUITY,
    MARGIN_PER_BTC_STRADDLE_USD,
    MARGIN_PER_POSITION_USD,
    MAX_ACTIVE_POSITIONS,
    MIN_OBSERVATIONS,
    POSITION_SIZE_BTC,
    process,
)
from tools.run_r11_vol_risk_premium import sha256_file  # noqa: E402

SPEC_PATH = ROOT / "research_multi_strategy/R11_FORWARD_PAPER_CONDITIONAL_T032_20261025.md"
OUTPUT_DEFAULT = ROOT / "artifacts/r11_forward_paper_t032_verified"
LEGACY = ROOT / "artifacts/r11_forward_paper_t032_20261025"
LABEL = "com.quant.r11forward.t032"
UTC = timezone.utc


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _latest_real_boundary_ts(output: Path, prefix: str) -> int | None:
    daily_rows = [row for row in read_jsonl(output / f"{prefix}equity_daily.jsonl") if row.get("run_mode") == "real_boundary"]
    if not daily_rows:
        return None
    latest = max(daily_rows, key=lambda row: int(row["timestamp"]))
    observed_ts = int(latest["timestamp"])
    matching_snapshot = next(
        (row for row in reversed(read_jsonl(output / f"{prefix}snapshots.jsonl")) if int(row.get("timestamp", -1)) == observed_ts),
        {},
    )
    return int(matching_snapshot.get("scheduled_decision_ts", observed_ts))


def _append_forward_gap(output: Path, previous_ts: int | None, current_ts: int) -> dict[str, Any] | None:
    if previous_ts is None or current_ts - previous_ts <= DAY_MS:
        return None
    previous_date = datetime.fromtimestamp(previous_ts / 1000, UTC).date()
    current_date = datetime.fromtimestamp(current_ts / 1000, UTC).date()
    missed_dates = [(previous_date + timedelta(days=offset)).isoformat()
                    for offset in range(1, (current_date - previous_date).days)]
    if not missed_dates:
        return None
    path = output / "forward_gaps.jsonl"
    existing = read_jsonl(path)
    if any(int(row.get("current_observation_ts", -1)) == current_ts for row in existing):
        return None
    record = {
        "previous_observation_ts": previous_ts,
        "previous_observation_iso": datetime.fromtimestamp(previous_ts / 1000, UTC).isoformat(),
        "current_observation_ts": current_ts,
        "current_observation_iso": datetime.fromtimestamp(current_ts / 1000, UTC).isoformat(),
        "missed_dates": missed_dates,
        "gap_days": len(missed_dates),
        "reason": "missing_observation",
    }
    with path.open("a") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def _performance_metrics(daily_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    rows = sorted(
        (row for row in daily_rows if row.get("run_mode") == "real_boundary"),
        key=lambda row: int(row["timestamp"]),
    )
    if len(rows) < MIN_OBSERVATIONS:
        return None
    equity_values = [INITIAL_EQUITY] + [float(row["equity"]) for row in rows]
    returns: list[float] = []
    for previous, current in zip(equity_values, equity_values[1:]):
        returns.append((current / previous) - 1.0 if previous > 0 else -1.0)
    elapsed_days = max(1.0, (int(rows[-1]["timestamp"]) - int(rows[0]["timestamp"])) / DAY_MS + 1.0)
    final_equity = equity_values[-1]
    annualized_return = (final_equity / INITIAL_EQUITY) ** (365.0 / elapsed_days) - 1.0 if final_equity > 0 else -1.0
    daily_std = statistics.stdev(returns) if len(returns) > 1 else 0.0
    mean_return = statistics.mean(returns) if returns else 0.0
    sharpe = mean_return / daily_std * math.sqrt(365.0) if daily_std > 0 else (0.0 if mean_return == 0 else None)
    peak = equity_values[0]
    drawdowns = []
    for equity in equity_values:
        peak = max(peak, equity)
        drawdowns.append(equity / peak - 1.0 if peak > 0 else -1.0)
    tail_count = max(1, math.ceil(len(returns) * 0.01))
    cvar99 = statistics.mean(sorted(returns)[:tail_count]) if returns else None
    return {
        "observations": len(rows),
        "annualized_return": annualized_return,
        "sharpe": sharpe,
        "max_drawdown": min(drawdowns),
        "cvar99": cvar99,
        "gate": "comparison_ready" if annualized_return >= 0.057 else "rejected",
    }


def _render_forward_status(report: dict[str, Any]) -> str:
    lines = [
        "# R11 Forward Status",
        "",
        f"- run mode: `{report['run_mode']}`",
        f"- forward gap count: `{report['forward_gap_count']}`",
        f"- rejection threshold: annualized return >= `{0.057:.1%}` after `{MIN_OBSERVATIONS}` real observations",
        "",
    ]
    for name in ("conditional", "unconditional"):
        row = report[name]
        lines += [
            f"## {name.title()}",
            "",
            f"- observations: `{row['observations']} / {MIN_OBSERVATIONS}`",
            f"- decision: `{row['decision']}`",
            f"- entry IV: `{row['entry_dvol_1h'] if row['entry_dvol_1h'] is not None else 'unknown'}`",
            f"- trailing median: `{row['trailing_252d_median'] if row['trailing_252d_median'] is not None else 'unknown'}`",
            f"- equity: `{row['equity']}`; cumulative PnL: `{row['cumulative_pnl_usd']}` USDT",
            f"- active positions: `{row.get('active_positions')}`; cap: `{row.get('position_cap', MAX_ACTIVE_POSITIONS)}`; margin: `{row.get('margin_used_usd')}` / `{row.get('margin_per_position_usd', MARGIN_PER_POSITION_USD)}` USDT per position; spread: `{row['observed_spread_pct']}`%",
        ]
        metrics = row.get("performance")
        if metrics is None:
            lines.append(f"- annualized / Sharpe / maxDD / CVaR99: pending until {MIN_OBSERVATIONS} real observations")
        else:
            sharpe = "undefined" if metrics["sharpe"] is None else f"{metrics['sharpe']:.3f}"
            lines += [
                f"- annualized: `{metrics['annualized_return']:.2%}`; Sharpe: `{sharpe}`; maxDD: `{metrics['max_drawdown']:.2%}`; CVaR99: `{metrics['cvar99']:.2%}`",
                f"- gate: `{metrics['gate']}`",
            ]
        lines.append("")
    gaps = report.get("forward_gaps", [])
    if gaps:
        lines += ["## Missed Dates", "", "| missed dates | gap days | reason |", "|---|---:|---|"]
        lines.extend(f"| {', '.join(gap['missed_dates'])} | {gap['gap_days']} | {gap['reason']} |" for gap in gaps)
        lines.append("")
    return "\n".join(lines)


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def git_value(args: list[str]) -> str:
    try:
        return subprocess.check_output(args, cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _track_summary(output: Path, prefix: str, report: dict[str, Any]) -> dict[str, Any]:
    ledger = read_jsonl(output / f"{prefix}ledger_events.jsonl")
    skips = sum(event.get("event") == "skipped_low_iv" for event in ledger)
    unknowns = sum(event.get("event") == "conditional_unknown" for event in ledger)
    latest = report.get("latest_daily") or {}
    decision = (report.get("conditional_entry") or {}).get("decision", "unconditional")
    conditional_entry = report.get("conditional_entry") or {}
    return {
        "prefix": prefix,
        "decision": decision,
        "entry_dvol_1h": conditional_entry.get("entry_dvol_1h"),
        "trailing_252d_median": conditional_entry.get("trailing_252d_median"),
        "history_rows": conditional_entry.get("history_rows"),
        "history_spacing_ms": conditional_entry.get("history_spacing_ms"),
        "history_span_days": conditional_entry.get("history_span_days"),
        "active_positions": latest.get("active_positions"),
        "position_cap": latest.get("position_cap"),
        "margin_per_position_usd": latest.get("margin_per_position_usd"),
        "margin_used_usd": latest.get("margin_used_usd"),
        "initial_equity": latest.get("initial_equity", INITIAL_EQUITY),
        "equity": latest.get("equity"),
        "cumulative_pnl_usd": (float(latest["equity"]) - INITIAL_EQUITY) if latest.get("equity") is not None else None,
        "cash_equity": latest.get("cash_equity"),
        "daily_pnl_usd": latest.get("daily_pnl_usd"),
        "observed_spread_pct": latest.get("observed_spread_pct"),
        "observations": report.get("observations"),
        "live_observations": report.get("live_observations"),
        "skipped_low_iv": skips,
        "conditional_unknown": unknowns,
        "lifecycle_event_counts": report.get("lifecycle_event_counts", {}),
    }


def _write_plist(output: Path, destination: Path) -> None:
    # A launchd calendar event follows the host time zone. Use the UTC-aware loop.
    plist = {
        "Label": LABEL, "WorkingDirectory": str(ROOT),
        "ProgramArguments": [str(ROOT / ".venv/bin/python"), str(ROOT / "tools/r11_forward_watchdog.py"),
                             "--output", str(destination)],
        "RunAtLoad": True, "KeepAlive": True,
    }
    (output / f"{LABEL}.plist").write_bytes(plistlib.dumps(plist))


def _write_manifest(output: Path, report: dict[str, Any], destination: Path, *,
                    timestamps, now_ms, received_ns) -> None:
    previous = destination / "manifest.json"
    history = json.loads(previous.read_text()) if previous.exists() else {}
    files = history.get("files", {})
    for path in sorted(output.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            actual = (destination / path.relative_to(output)).resolve()
            try:
                name = str(actual.relative_to(ROOT.resolve()))
            except ValueError:
                name = str(actual)
            files[name] = {"sha256": sha256_file(path), "bytes": path.stat().st_size}
    manifest = {
        "task": "T032",
        "run_id": RUN_ID,
        "execution_evidence": "forward_paper",
        "spec_sha256": report["spec_sha256"],
        "code_sha256": sha256_file(Path(__file__)),
        "state_runner_code_sha256": sha256_file(ROOT / "tools/run_r11_forward_paper_t027.py"),
        "conditional_rule": "entry_dvol_1h >= median(previous_252_valid_entry_observations)",
        "conditional_prefix": "conditional_",
        "unconditional_prefix": "unconditional_",
        "git_commit": git_value(["git", "rev-parse", "HEAD"]),
        "git_dirty": bool(git_value(["git", "status", "--porcelain"])),
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "files": files,
    }
    # 两轨的持仓查询、缓存归档和文件摘要均可能耗时，发布前按同一时刻重新核验。
    snapshot = report["conditional_report"]["snapshot"]
    checked_ms = now_ms
    if checked_ms is None:
        elapsed_ms = (time.monotonic_ns() - received_ns) // 1_000_000
        checked_ms = max(int(time.time() * 1000), snapshot["received_ms"] + elapsed_ms)
    if not 0 <= checked_ms - snapshot["scheduled_decision_ts"] <= DAILY_WINDOW_MS:
        raise RuntimeError("UTC decision window closed before commit")
    if len(timestamps) < 3:
        raise RuntimeError("missing quote evidence before publish")
    for name, timestamp in timestamps.items():
        require_fresh_quote_timestamp(timestamp, now_ms=checked_ms, label=name)
    manifest["quote_checks"] = history.get("quote_checks", {})
    manifest["quote_checks"][str(snapshot["timestamp"])] = {
        "checked_ms": checked_ms, "timestamps": timestamps,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def run(output: Path = OUTPUT_DEFAULT, *, now_ms: int | None = None, record_entry: bool = False,
        daily: bool = False, dry_run_lifecycle: bool = False) -> dict[str, Any]:
    spec_hash = sha256_file(SPEC_PATH)
    sha256_file(runner.SPEC_PATH)
    sha256_file(runner.T026_SPEC_PATH)
    output = output.resolve()
    if output == LEGACY.resolve():
        raise RuntimeError("unverified historical directory is read-only")
    if not dry_run_lifecycle and not (daily and record_entry):
        raise ValueError("use --daily --record-entry or --dry-run-lifecycle")
    if output == OUTPUT_DEFAULT.resolve() and not dry_run_lifecycle and now_ms is not None:
        raise ValueError("manual timestamp forbidden for verified daily book")
    with r11_batch.locked(output, dry_run=dry_run_lifecycle):
        at = int(time.time()*1000) if now_ms is None else now_ms
        if not dry_run_lifecycle:
            if at % DAY_MS > DAILY_WINDOW_MS:
                return {"run_mode": "skipped_outside_boundary", "no_real_orders": True}
            if any(p for p in output.glob("*.json*") if "dryrun_" not in p.name):
                result = audit(output)
                if not result["passed"]:
                    raise RuntimeError(f"unverified paper history: {result['errors']}")
        previous = output / ("dryrun_REPORT.json" if dry_run_lifecycle else "REPORT.json")
        if previous.exists():
            report = json.loads(previous.read_text())
            previous_day = report["conditional_report"]["snapshot"]["scheduled_decision_ts"]
            if previous_day > at:
                raise RuntimeError("refusing out-of-order forward-paper run")
            if previous_day == at - at % DAY_MS:
                return report
        with r11_batch.batch(output, dry_run_lifecycle) as stage:
            return _run_staged(stage, output, spec_hash, now_ms=now_ms, record_entry=record_entry,
                               daily=daily, dry_run_lifecycle=dry_run_lifecycle)


def _run_staged(output, destination, spec_hash, *, now_ms, record_entry, daily, dry_run_lifecycle):
    from tools.run_r11_conditional import live_entry_gate
    at = int(time.time()*1000) if now_ms is None else now_ms
    gate_ts = at - at % DAY_MS
    gate = live_entry_gate(gate_ts, output)
    if dry_run_lifecycle and (output / "conditional_dvol_history.jsonl").exists():
        (output / "conditional_dvol_history.jsonl").rename(output / "conditional_dryrun_dvol_history.jsonl")
    snapshot_data = runner.fetch_snapshot(now_ms, output=output)
    received_ns = time.monotonic_ns()
    if snapshot_data[0]["scheduled_decision_ts"] != gate_ts:
        raise RuntimeError("UTC day changed during capture")
    snapshot, _ = snapshot_data
    if daily and not dry_run_lifecycle and snapshot["schedule_status"] != "on_boundary":
        raise RuntimeError("missed UTC decision window during capture")
    if not dry_run_lifecycle:
        snapshot["quote_check_required"] = True
    shared_marks = {}
    previous_boundary_ts = None if dry_run_lifecycle else _latest_real_boundary_ts(output, "conditional_")
    conditional = process(output, now_ms=now_ms, record_entry=record_entry, daily=daily,
                          dry_run_lifecycle=dry_run_lifecycle, conditional_entry=True,
                          file_prefix="conditional_", entry_gate=gate, snapshot_data=snapshot_data, shared_marks=shared_marks)
    unconditional = process(output, now_ms=now_ms, record_entry=record_entry, daily=daily,
                            dry_run_lifecycle=dry_run_lifecycle, conditional_entry=False,
                            file_prefix="unconditional_", snapshot_data=snapshot_data, shared_marks=shared_marks)
    if conditional["snapshot"]["timestamp"] != unconditional["snapshot"]["timestamp"]:
        raise RuntimeError("mismatched dual-track observations")
    if not dry_run_lifecycle and daily and conditional.get("run_mode") == "real_boundary":
        current_snapshot = conditional.get("snapshot", {})
        current_boundary_ts = int(current_snapshot.get("scheduled_decision_ts", current_snapshot["timestamp"]))
        _append_forward_gap(output, previous_boundary_ts, current_boundary_ts)
    forward_gaps = read_jsonl(output / "forward_gaps.jsonl")
    file_mode = "dryrun_" if dry_run_lifecycle else ""
    conditional_summary = _track_summary(output, "conditional_"+file_mode, conditional)
    unconditional_summary = _track_summary(output, "unconditional_"+file_mode, unconditional)
    conditional_summary["performance"] = _performance_metrics(read_jsonl(output / "conditional_equity_daily.jsonl"))
    unconditional_summary["performance"] = _performance_metrics(read_jsonl(output / "unconditional_equity_daily.jsonl"))
    file_mode = "dryrun_" if dry_run_lifecycle else ""
    # Keep original response bytes for each run so all historical request hashes remain verifiable.
    timestamps = {}
    cache = output / "raw_cache"
    if cache.exists():
        archive = output / (file_mode + "quotes") / str(snapshot["timestamp"])
        archive.parent.mkdir(exist_ok=True)
        cache.rename(archive)
        for prefix in ("conditional_", "unconditional_"):
            path = output / f"{prefix}{file_mode}api_requests.jsonl"
            rows = read_jsonl(path)
            for row in rows:
                original = ROOT / row["cache"]
                if original.parent != cache:
                    continue
                evidence = archive / original.name
                if sha256_file(evidence) != row["sha256"]:
                    evidence = archive / f"{original.stem}.{row['sha256']}.json"
                    if not evidence.is_file() or sha256_file(evidence) != row["sha256"]:
                        raise RuntimeError("inconsistent quote evidence before publish")
                if original.name.startswith("ticker_") and evidence.name not in timestamps:
                    timestamps[evidence.name] = json.loads(evidence.read_bytes())["result"].get("timestamp")
                row["cache"] = str(destination / evidence.relative_to(output))
            runner.write_jsonl(path, rows)
    for prefix, track in (("conditional_",conditional),("unconditional_",unconditional)):
        track["live_state_path"] = str(destination / f"{prefix}{file_mode}equity_state.json")
        (output / f"{prefix}{file_mode}REPORT.json").write_text(
            json.dumps(track, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    report = {
        "task": "T032",
        "run_id": RUN_ID,
        "strategy_id": "r11_forward_paper_conditional_dual_track_v2",
        "exit_policy": "observed ask on the last daily UTC boundary before expiry or after 30 days",
        "pnl_limitations": ["perp_funding_not_included", "option_fees_not_included", "linear_hedge_approximation"],
        "deployment_ready": False,
        "execution_evidence": "forward_paper",
        "run_mode": "dry_run" if dry_run_lifecycle else ("real_boundary" if daily and conditional.get("run_mode") == "real_boundary" else "capture"),
        "spec_sha256": spec_hash,
        "conditional_rule": {
            "entry_iv_source": "Deribit DVOL 1h close at exact UTC entry",
            "trailing_window": 252,
            "condition": "entry_dvol_1h >= median(previous_252_valid_entry_observations)",
            "holding_days": 30,
            "quantity_per_leg_btc": 0.1,
            "position_capacity": {
                "max_active_positions": MAX_ACTIVE_POSITIONS,
                "margin_per_btc_straddle_usd": MARGIN_PER_BTC_STRADDLE_USD,
                "position_size_btc": POSITION_SIZE_BTC,
                "margin_per_position_usd": MARGIN_PER_POSITION_USD,
                "formula": "min(max_active_positions, floor(initial_equity / margin_per_position_usd))",
                "source": "T026",
            },
            "low_iv_event": "skipped_low_iv",
            "unknown_event": "conditional_unknown",
        },
        "conditional": conditional_summary,
        "unconditional": unconditional_summary,
        "forward_gap_count": len(forward_gaps),
        "forward_gaps": forward_gaps,
        "conditional_report": conditional,
        "unconditional_report": unconditional,
        "state_paths": {
            "conditional": str(destination / f"conditional_{file_mode}equity_state.json"),
            "unconditional": str(destination / f"unconditional_{file_mode}equity_state.json"),
        },
        "no_real_orders": True,
        "conclusion": "Collect at least 20-30 UTC-boundary paper observations before comparing conditional and unconditional execution; historical synthetic MDE warnings remain applicable.",
    }
    report_json_path = output / f"{file_mode}REPORT.json"
    report_md_path = output / f"{file_mode}REPORT.md"
    status_path = output / f"{file_mode}FORWARD_STATUS.md"
    status_path.write_text(_render_forward_status(report))
    report_json_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    md = [
        "# T032 R11 conditional daily forward paper",
        "",
        "- execution_evidence: `forward_paper`",
        f"- run_mode: `{report['run_mode']}`",
        f"- spec_sha256: `{report['spec_sha256']}`",
        f"- forward_gap_count: `{report['forward_gap_count']}`",
        "- paper-only: no order or hedge endpoint is called",
        "",
        "The conditional and unconditional tracks share the read-only quote cache and keep separate ledgers and equity state files.",
        "",
        "## Daily decision and equity",
        "",
        "| track | decision | entry DVOL 1h | trailing median | active / cap | margin used | equity | daily PnL | observations | skipped_low_iv |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, key in (("conditional", "conditional"), ("unconditional", "unconditional")):
        row = report[key]
        md.append(f"| {name} | {row['decision']} | {row['entry_dvol_1h'] if row['entry_dvol_1h'] is not None else 'unknown'} | {row['trailing_252d_median'] if row['trailing_252d_median'] is not None else 'unknown'} | {row['active_positions']} / {row.get('position_cap', MAX_ACTIVE_POSITIONS)} | {row.get('margin_used_usd')} / {row.get('margin_per_position_usd', MARGIN_PER_POSITION_USD)} | {row['equity']} | {row['daily_pnl_usd']} | {row['observations']} | {row['skipped_low_iv']} |")
    file_mode = "dryrun_" if dry_run_lifecycle else ""
    md += [
        "",
        "## Files",
        "",
        f"- Conditional: `conditional_{file_mode}ledger_events.jsonl`, `conditional_{file_mode}equity_state.json`, `conditional_{file_mode}equity_daily.jsonl`.",
        f"- Baseline: `unconditional_{file_mode}ledger_events.jsonl`, `unconditional_{file_mode}equity_state.json`, `unconditional_{file_mode}equity_daily.jsonl`.",
        f"- DVOL history in `conditional_{file_mode}dvol_history.jsonl`.",
        f"- DVOL gate history: `{report['conditional']['history_rows']}` daily rows, spacing `{report['conditional']['history_spacing_ms']}` ms, span `{report['conditional']['history_span_days']}` days.",
        "- Dry-run lifecycle files are isolated and do not advance live state." if dry_run_lifecycle else "- Live files are appended only at a UTC boundary and are idempotent by timestamp.",
        "",
        "At least 20–30 daily observations are required before an execution comparison. A low-IV decision is recorded as `skipped_low_iv` and creates no conditional fill. A missing current DVOL or incomplete trailing window is fail-closed as `conditional_unknown`.",
        "",
        "## Schedule",
        "",
        "Use the UTC watchdog with the project virtual environment. Install only one scheduler.",
        "V2 exits at the last observable UTC boundary before expiry or after 30 days.",
        "Research estimate only. Linear hedge approximation excludes funding and option fees.",
        "",
    ]
    report_md_path.write_text("\n".join(md))
    if not dry_run_lifecycle:
        reproduce = output / "reproduce.sh"
        cmd = shlex.join([str(ROOT / ".venv/bin/python"),str(Path(__file__).resolve()),"--output",
                          str(destination),"--once","--record-entry","--dry-run-lifecycle"])
        reproduce.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + cmd + "\n")
        reproduce.chmod(0o755)
        _write_plist(output, destination)
        _write_manifest(output, report, destination, timestamps=timestamps, now_ms=now_ms,
                        received_ns=received_ns)
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT_DEFAULT)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--daily", action="store_true")
    parser.add_argument("--record-entry", action="store_true")
    parser.add_argument("--dry-run-lifecycle", action="store_true")
    parser.add_argument("--timestamp-ms", type=int, default=None)
    args = parser.parse_args()
    if args.timestamp_ms is not None and not args.dry_run_lifecycle:
        parser.error("--timestamp-ms requires --dry-run-lifecycle")
    if not args.dry_run_lifecycle and (args.once or not args.daily or not args.record_entry):
        parser.error("use --daily --record-entry or --dry-run-lifecycle")
    report = run(args.output, now_ms=args.timestamp_ms, record_entry=args.record_entry, daily=args.daily, dry_run_lifecycle=args.dry_run_lifecycle)
    if report["run_mode"] == "skipped_outside_boundary":
        print(report["run_mode"])
        raise SystemExit(2)
    print(report["run_mode"], report["conditional"]["decision"], report["conditional"]["equity"], report["unconditional"]["equity"])


if __name__ == "__main__":
    main()
