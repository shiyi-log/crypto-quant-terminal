"""Read-only audit of R11 daily observations, raw evidence and replayed books."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.run_r11_forward_paper import DAY_MS, MAX_QUOTE_AGE_MS, DAILY_WINDOW_MS, sha256_file  # noqa: E402
from tools.run_r11_forward_paper_t027 import read_jsonl, rebuild_state_from_ledger  # noqa: E402

RUN_ID = "r11-forward-paper-t032-verified-v2"


def audit(directory: Path) -> dict:
    directory = directory.resolve()
    errors = []
    tracks = {}
    hashes = {}

    def matches(name, expected):
        path = (ROOT / name).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            return False
        if path not in hashes:
            hashes[path] = sha256_file(path)
        return hashes[path] == expected

    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if manifest.get("run_id") != RUN_ID:
        errors.append("legacy_or_missing_manifest")
    files = manifest.get("files", {})
    invalid = [name for name, item in files.items() if not matches(name, item["sha256"])]
    if invalid:
        errors.append("manifest_hash_mismatch")
    covered = {(ROOT/name).resolve() for name in files}
    # 每份已校验的原始报价只解码一次，供两轨审计复用。
    tickers = {}
    for p in covered - {(ROOT/name).resolve() for name in invalid}:
        if p.parent.parent == directory / "quotes" and p.name.startswith("ticker_"):
            try:
                value = json.loads(p.read_bytes())["result"]["timestamp"]
            except (OSError, ValueError, KeyError, TypeError):
                value = None
            tickers.setdefault(p.parent.name, {})[p.name] = value
    if directory/"REPORT.json" not in covered:
        errors.append("missing_dual_report")
    evidence = []
    for track in ("conditional","unconditional"):
        def path(suffix):
            return directory/f"{track}_{suffix}"
        daily = [r for r in read_jsonl(path("equity_daily.jsonl")) if r.get("run_mode")=="real_boundary"]
        snapshots = {r["timestamp"]: r for r in read_jsonl(path("snapshots.jsonl"))}
        events = read_jsonl(path("ledger_events.jsonl"))
        ledger_ts = [r["timestamp"] for r in events if r["event"]=="snapshot"]
        requests = read_jsonl(path("api_requests.jsonl"))
        failed_requests = sum(not matches(r["cache"],r["sha256"]) for r in requests)
        if failed_requests or not requests:
            errors.append(f"{track}_quote_evidence")
        required = ("equity_daily.jsonl", "snapshots.jsonl", "api_requests.jsonl", "ledger_events.jsonl", "equity_state.json", "REPORT.json")
        if any(path(name) not in covered for name in required):
            errors.append(f"{track}_manifest_incomplete")
        observations = []
        stale_days = 0
        market = []
        for row in daily:
            ts = row["timestamp"]
            snap = snapshots.get(ts,{})
            received = snap.get("received_ms",ts)
            legs = snap.get("legs",{})
            times = [legs.get(side,{}).get("ticker_timestamp") for side in ("call","put")] + [snap.get("perp",{}).get("timestamp")]
            ages = [received - t for t in times if type(t) is int and t > 0]
            reasons = []
            if len(ages) != 3:
                reasons.append("missing_timestamp")
            if snap.get("quote_check_required"):
                check = manifest.get("quote_checks", {}).get(str(ts), {})
                checked = check.get("checked_ms")
                stamps = check.get("timestamps", {})
                # 老账本只有采集时间。新批次还要覆盖两轨的持仓报价，逐份核对归档原文。
                raw = tickers.get(str(ts), {})
                if (type(checked) is not int or not received <= checked <= ts - ts % DAY_MS + DAILY_WINDOW_MS
                        or len(raw) < 3 or stamps != raw
                        or any(type(v) is not int or v <= 0 for v in raw.values())):
                    reasons.append("invalid_quote_check")
                else:
                    ages.extend(checked - value for value in raw.values())
            if ages and min(ages)<0:
                reasons.append("future_quote")
            if ages and max(ages)>MAX_QUOTE_AGE_MS:
                reasons.append("stale_quote")
            if ages and max(ages)>DAY_MS:
                stale_days += 1
            if ts % DAY_MS > DAILY_WINDOW_MS or snap.get("scheduled_decision_ts") != ts-ts%DAY_MS:
                reasons.append("outside_boundary")
            if ledger_ts.count(ts)!=1:
                reasons.append("ledger_snapshot_count")
            if reasons:
                observations.append({"timestamp":ts,"quote_ages_ms":ages,"reasons":reasons})
            market.append((ts, legs, snap.get("perp")))
        evidence.append(market)
        days = [row["timestamp"]//DAY_MS for row in daily]
        if observations or not daily or days!=sorted(set(days)) or ledger_ts != [row["timestamp"] for row in daily]:
            errors.append(f"{track}_observations")
        try:
            state = json.loads(path("equity_state.json").read_text())
            replayed = rebuild_state_from_ledger(path("ledger_events.jsonl"))
            if replayed != state or not daily or daily[-1]["equity"] != replayed["last_equity"]:
                errors.append(f"{track}_state_mismatch")
        except (KeyError, ValueError, OSError):
            errors.append(f"{track}_replay_error")
        tracks[track] = {"days":len(days),"over_one_day_old":stale_days,"invalid_observations":observations,
                         "request_count":len(requests),"invalid_requests":failed_requests}
    if evidence[0]!=evidence[1]:
        errors.append("track_market_mismatch")
    if (directory/".pending").exists():
        errors.append("publish_in_progress")
    return {"checked_at":datetime.now(timezone.utc).isoformat(),"passed":not errors,"errors":errors,
            "tracks":tracks,"invalid_manifest_files":invalid}


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    result = audit(parser.parse_args().directory)
    print(json.dumps(result,indent=2))
    raise SystemExit(0 if result["passed"] else 2)
