#!/usr/bin/env python3
"""Read-only candle completeness and exchange reconciliation audit.

The default reads PostgreSQL in a repeatable-read, read-only transaction.
Use --input for offline JSON or --binance-public for direct closed candles
from the project's public USD-M adapter. No source falls back to another.
REST reconciliation is opt-in. Reports are written locally
with ``--output``.  ``--persist`` is also opt-in and writes the finished report
to the ``documents`` table without changing candle data.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.candle_integrity_runtime import (
    atomic_write_json, inspect_window, load_policies, normalize_policy, read_database_windows,
)


METHOD = "candle_integrity_check_v1"
REST_URL = "https://fapi.binance.com/fapi/v1/klines"
DEFAULT_REQUIRED_FIELDS = (
    "quote_volume",
    "num_trades",
    "taker_buy_base",
    "taker_buy_quote",
    "flow_imbal",
    "flow_imbal_base",
)
DEFAULT_REST_FIELDS = (
    "num_trades",
    "quote_volume",
    "taker_buy_base",
    "taker_buy_quote",
)
TIMEFRAME_MS = {
    "s": 1_000,
    "m": 60_000,
    "h": 3_600_000,
    "d": 86_400_000,
    "w": 604_800_000,
}
IDENTITY_FIELDS = ("exchange", "market", "pair", "timeframe", "candle_type")
# Derived imbalance fields and the column whose zero value makes them undefined.
DERIVED_DENOMINATORS = {
    "flow_imbal": "quote_volume",
    "flow_imbal_q": "quote_volume",
    "flow_imbal_base": "volume",
}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
PUBLIC_SOURCE = "binance_usdm_public"


class IntegrityGateError(RuntimeError):
    """The local monitor is explicitly disabled or cannot be safely configured."""


def require_integrity_monitor_gate() -> None:
    """Read only the original monitor switch. Absent overrides default to enabled."""
    key = "integrity.monitor_enabled"
    path = PROJECT_ROOT / "auth/gates.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise IntegrityGateError(f"cannot read {key}") from exc
    if isinstance(state, dict) and key not in state:
        return
    entry = state.get(key) if isinstance(state, dict) else None
    if not isinstance(entry, dict) or entry.get("current_value") is not True:
        raise IntegrityGateError(f"{key} is disabled or invalid")


def database_url() -> str:
    """The legacy project's .env is relevant only to PostgreSQL operations."""
    if "QUANT_DATABASE_URL" in os.environ:
        return os.environ["QUANT_DATABASE_URL"]
    from dotenv import dotenv_values

    return dotenv_values(PROJECT_ROOT / ".env").get("QUANT_DATABASE_URL") or ""


def source_name(args: argparse.Namespace) -> str:
    if getattr(args, "binance_public", False):
        return PUBLIC_SOURCE
    return "offline_snapshot" if getattr(args, "input", None) else "postgresql"


@contextmanager
def public_watch_lock():
    """Do not double the public request rate if a second scheduler starts."""
    import fcntl

    path = PROJECT_ROOT / "logs/candle-integrity-public.lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _denominator_value(row: dict[str, Any], name: str) -> Any:
    value = row["extras"].get(name)
    if value is None and name == "volume":
        value = row.get("volume", row["extras"].get("volume"))
    return value


def timeframe_milliseconds(timeframe: str) -> int:
    """Return a fixed-width timeframe in milliseconds."""
    match = re.fullmatch(r"([1-9]\d*)([smhdw])", str(timeframe))
    if match is None:
        raise ValueError(f"unsupported fixed-width timeframe: {timeframe!r}")
    count, unit = int(match.group(1)), match.group(2)
    return count * TIMEFRAME_MS[unit]


def _finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _nonnegative_integer(value: Any) -> bool:
    if not _finite_number(value):
        return False
    number = float(value)
    return number >= 0 and number.is_integer()


def _field_present(extras: dict[str, Any], name: str) -> bool:
    value = extras.get(name)
    if name == "num_trades":
        return _nonnegative_integer(value)
    if name in {"quote_volume", "taker_buy_base", "taker_buy_quote"}:
        return _finite_number(value) and float(value) >= 0
    if name in {"flow_imbal", "flow_imbal_base", "flow_imbal_q"}:
        return _finite_number(value) and -1 <= float(value) <= 1
    return _finite_number(value)


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _normalize_dataset(value: dict[str, Any], index: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"dataset {index} must be an object")
    identity = {}
    for name in IDENTITY_FIELDS:
        item = value.get(name)
        if not isinstance(item, str) or not item:
            raise ValueError(f"dataset {index} has invalid {name}")
        identity[name] = item
    rows = value.get("rows", [])
    if not isinstance(rows, list):
        raise ValueError(f"dataset {index} rows must be a list")
    normalized = []
    for row_index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"dataset {index} row {row_index} must be an object")
        try:
            timestamp = int(row["timestamp"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"dataset {index} row {row_index} has invalid timestamp") from exc
        if timestamp < 0 or float(row["timestamp"]) != timestamp:
            raise ValueError(f"dataset {index} row {row_index} has invalid timestamp")
        extras = row.get("extras", {})
        if not isinstance(extras, dict):
            raise ValueError(f"dataset {index} row {row_index} extras must be an object")
        normalized_row = {"timestamp": timestamp, "extras": extras}
        # ``volume`` is a candle column rather than an extra in PostgreSQL.
        # Keep it available for the base-volume imbalance formula while still
        # accepting offline snapshots that place it inside ``extras``.
        if "volume" in row:
            normalized_row["volume"] = row["volume"]
        normalized.append(normalized_row)
    metadata = {name: value[name] for name in ("check_window", "read_error",
                "read_started_at_utc", "read_finished_at_utc") if name in value}
    return {**identity, **metadata, "policy": normalize_policy(value), "rows": normalized}


def normalize_snapshot(payload: Any) -> list[dict[str, Any]]:
    """Accept ``{"datasets": [...]}`` or a bare dataset list."""
    if isinstance(payload, list):
        datasets = payload
    elif isinstance(payload, dict) and isinstance(payload.get("datasets"), list):
        datasets = payload["datasets"]
    else:
        raise ValueError("input must contain a datasets list")
    normalized = [_normalize_dataset(dataset, index) for index, dataset in enumerate(datasets)]
    identities = [tuple(dataset[name] for name in IDENTITY_FIELDS) for dataset in normalized]
    if len(set(identities)) != len(identities):
        raise ValueError("input contains duplicate dataset identities")
    return normalized


def _gap_records(timestamps: list[int], interval: int, limit: int = 100) -> tuple[list[dict], int]:
    gaps: list[dict[str, Any]] = []
    for previous, current in zip(timestamps, timestamps[1:]):
        difference = current - previous
        if difference == interval:
            continue
        missing = difference // interval - 1 if difference > interval and difference % interval == 0 else None
        gaps.append({
            "after_timestamp": previous,
            "timestamp": current,
            "observed_interval_ms": difference,
            "expected_interval_ms": interval,
            "missing_bars": missing,
        })
    return gaps[:limit], len(gaps)


def inspect_dataset(
    dataset: dict[str, Any],
    *,
    required_fields: tuple[str, ...] = DEFAULT_REQUIRED_FIELDS,
    min_coverage: float = 1.0,
    max_age_bars: int | None = None,
    as_of_ms: int | None = None,
    formula_check: bool = True,
) -> dict[str, Any]:
    """Inspect one normalized or raw dataset without I/O."""
    dataset = _normalize_dataset(dataset, 0)
    if (max_age_bars is not None
            and (isinstance(max_age_bars, bool) or max_age_bars < 0)):
        raise ValueError("max_age_bars must be non-negative")
    if as_of_ms is not None and (isinstance(as_of_ms, bool) or as_of_ms < 0):
        raise ValueError("as_of_ms must be non-negative")
    policy = dataset["policy"]
    if policy.get("required_fields") is not None:
        required_fields = tuple(policy["required_fields"])
    elif dataset["candle_type"] in {"mark", "mark_ohlc", "index", "premiumIndex"}:
        required_fields = ()
        formula_check = False
    if policy["mode"] == "active":
        max_age_bars = policy.get("max_age_bars", max_age_bars)
    rows = dataset["rows"]
    timestamps = [row["timestamp"] for row in rows]
    counts = Counter(timestamps)
    unique_timestamps = sorted(counts)
    duplicates = sum(count - 1 for count in counts.values() if count > 1)
    result: dict[str, Any] = {
        **{name: dataset[name] for name in IDENTITY_FIELDS},
        "policy": policy,
        **{name: dataset[name] for name in ("check_window", "read_error",
          "read_started_at_utc", "read_finished_at_utc") if name in dataset},
        "latest_observed_timestamp": unique_timestamps[-1] if unique_timestamps else None,
        "latest_final_closed_timestamp": None,
        "row_count": len(rows),
        "first_timestamp": unique_timestamps[0] if unique_timestamps else None,
        "last_timestamp": unique_timestamps[-1] if unique_timestamps else None,
        "duplicate_timestamp_count": duplicates,
        "gap_count": 0,
        "gaps": [],
        "fields": {},
        "flow_formula": {"status": "unknown", "checked": 0, "mismatch_count": 0, "mismatches": []},
        "rest_reconciliation": {"status": "not_requested"},
        "errors": [],
        "warnings": [],
    }
    try:
        interval = timeframe_milliseconds(dataset["timeframe"])
        result["expected_interval_ms"] = interval
        result["gaps"], result["gap_count"] = _gap_records(unique_timestamps, interval)
        if any(timestamp % interval for timestamp in timestamps):
            result["errors"].append("timestamp_misaligned")
        if result["gap_count"]:
            result["errors"].append("timestamp_gaps")
        observed_at = (as_of_ms if as_of_ms is not None
                       else int(datetime.now(timezone.utc).timestamp() * 1000))
        final_timestamps = [row["timestamp"] for row in rows
                            if row["extras"].get("closed") is True
                            and row["timestamp"] % interval == 0
                            and row["timestamp"] + interval <= observed_at]
        final_timestamp = max(final_timestamps) if final_timestamps else None
        result["latest_final_closed_timestamp"] = final_timestamp
        if dataset.get("check_window") and not dataset.get("read_error"):
            coverage = inspect_window(rows, dataset["check_window"], interval=interval,
                                      as_of_ms=observed_at)
            if coverage is not None:
                result["window_coverage"] = coverage
                if coverage["missing_closed_rows"]:
                    result["errors"].append("window_coverage_missing")
        if policy["mode"] == "frozen":
            result["tail"] = {"status": "not_applicable_frozen", "passes": None}
        elif max_age_bars is not None:
            end = final_timestamp + interval if final_timestamp is not None else None
            age = max(0, observed_at - end) if end is not None else None
            result["tail"] = {
                "as_of_ms": observed_at, "last_closed_end_ms": end,
                "age_ms": age, "age_bars": age / interval if age is not None else None,
                "max_age_bars": max_age_bars,
                "passes": age is not None and age <= max_age_bars * interval,
            }
            if not result["tail"]["passes"]:
                result["errors"].append("stale_tail")
    except ValueError:
        result["expected_interval_ms"] = None
        result["errors"].append("unsupported_timeframe")
    if dataset.get("read_error"):
        result["errors"] = ["dataset_read_failed"]
        result["ok"] = False
        return result
    if duplicates:
        result["errors"].append("duplicate_timestamps")
    total = len(rows)
    if not rows:
        result["errors"].append("empty_dataset")
    # An imbalance is undefined on a bar whose denominator is exactly zero
    # (0/0).  Those rows cannot carry the field by construction, so they are
    # removed from the derived-field denominator while a missing numerator or
    # denominator still fails the independent source-field coverage check.
    derived_denominators = result.setdefault("field_denominators", {})
    for field in required_fields:
        denominator_name = DERIVED_DENOMINATORS.get(field)
        if denominator_name is None:
            denominator_rows = rows
        else:
            denominator_rows = [
                row for row in rows
                if not (_finite_number(_denominator_value(row, denominator_name))
                        and float(_denominator_value(row, denominator_name)) == 0)
            ]
        present = sum(_field_present(row["extras"], field) for row in rows)
        denominator = len(denominator_rows)
        coverage = present / denominator if denominator else 0.0
        passes = coverage >= min_coverage
        derived_denominators[field] = denominator
        result["fields"][field] = {
            "present": present,
            "missing": total - present,
            "denominator": denominator,
            "undefined": total - denominator,
            "coverage": coverage,
            "min_coverage": min_coverage,
            "passes": passes,
        }
        if not passes:
            result["errors"].append(f"field_coverage:{field}")
    # ``flow_imbal`` is the canonical quote-volume convention.  The base
    # convention is kept in ``flow_imbal_base`` so consumers can select it
    # explicitly.  ``flow_imbal_q`` is an optional legacy alias for the quote
    # convention and is checked only on datasets that provide it.
    formula_specs = (
        ("flow_imbal", "quote_volume", "taker_buy_quote", "flow_imbal_formula", True),
        ("flow_imbal_base", "volume", "taker_buy_base", "flow_imbal_base_formula", True),
        ("flow_imbal_q", "quote_volume", "taker_buy_quote", "flow_imbal_q_formula", False),
    )
    formula_reports: dict[str, dict[str, Any]] = {}
    all_mismatches: list[dict[str, Any]] = []
    canonical_checked = 0
    canonical_unavailable = 0
    total_unavailable = 0
    for flow_name, denominator_name, taker_name, error_name, required in (
            formula_specs if formula_check else ()):
        checked = 0
        unavailable = 0
        mismatches: list[dict[str, Any]] = []
        present_rows = 0
        for row in rows:
            extras = row["extras"]
            actual = extras.get(flow_name)
            if actual is None and not required:
                continue
            denominator = extras.get(denominator_name)
            if denominator is None and denominator_name == "volume":
                denominator = row.get("volume", extras.get("volume"))
            taker_value = extras.get(taker_name)
            if not (_finite_number(denominator) and _finite_number(taker_value)):
                continue
            present_rows += 1
            if float(denominator) <= 0:
                unavailable += 1
                continue
            if not _finite_number(actual):
                mismatch = {"timestamp": row["timestamp"], "actual": actual, "expected": None}
                mismatches.append(mismatch)
                all_mismatches.append({"formula": flow_name, **mismatch})
                continue
            checked += 1
            expected = 2 * float(taker_value) / float(denominator) - 1
            if not math.isclose(float(actual), expected, rel_tol=1e-9, abs_tol=1e-9):
                mismatch = {
                    "timestamp": row["timestamp"], "actual": actual,
                    "expected": expected,
                }
                mismatches.append(mismatch)
                all_mismatches.append({"formula": flow_name, **mismatch})
        status = "passed" if checked and not mismatches else "failed" if mismatches else "unknown"
        if not required and not present_rows:
            status = "not_present"
        formula_reports[flow_name] = {
            "status": status,
            "checked": checked,
            "zero_denominator_count": unavailable,
            "mismatch_count": len(mismatches),
            "mismatches": mismatches[:100],
            "denominator": denominator_name,
            "taker_field": taker_name,
            "required": required,
        }
        if flow_name == "flow_imbal":
            canonical_checked = checked
            canonical_unavailable = unavailable
        total_unavailable += unavailable
        if mismatches:
            result["errors"].append(error_name)
    flow_status = ("not_requested" if not formula_check
                   else "failed" if all_mismatches else "passed" if canonical_checked
                   else "unknown")
    result["flow_formula"] = {
        "status": flow_status,
        "checked": canonical_checked,
        "zero_quote_volume_count": canonical_unavailable,
        "zero_denominator_count": total_unavailable,
        "mismatch_count": len(all_mismatches),
        "mismatches": all_mismatches[:100],
        "canonical": "flow_imbal",
        "formulas": formula_reports,
    }
    if total_unavailable and not all_mismatches:
        result["warnings"].append("flow_formula_unavailable_for_zero_denominator")
    result["ok"] = not result["errors"]
    return result


def pair_to_symbol(pair: str) -> str:
    """Convert ccxt futures pair notation to Binance REST symbol."""
    match = re.fullmatch(r"([A-Za-z0-9]+)/(USDT|USDC)(?::(?:USDT|USDC))?", pair)
    if match is None:
        raise ValueError(f"unsupported REST pair: {pair!r}")
    return "".join(match.groups())


def fetch_rest_klines(
    pair: str,
    timeframe: str,
    *,
    limit: int = 10,
    now_ms: int | None = None,
    opener: Callable[..., Any] = urlopen,
    url: str = REST_URL,
) -> list[dict[str, Any]]:
    if not 1 <= limit <= 1500:
        raise ValueError("REST sample limit must be between 1 and 1500")
    if now_ms is None:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if now_ms < 0:
        raise ValueError("now_ms must be non-negative")
    symbol = pair_to_symbol(pair)
    # Bound endTime to the last completed interval. This keeps the response at
    # exactly ``limit`` closed bars even when the exchange includes the current
    # forming candle by default.
    interval = timeframe_milliseconds(timeframe)
    end_time = (now_ms // interval) * interval - 1
    query = urlencode({"symbol": symbol, "interval": timeframe, "limit": limit,
                       "endTime": end_time})
    request = Request(f"{url}?{query}", headers={"User-Agent": "quant-candle-integrity/1"})
    with opener(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, list):
        raise ValueError("Binance REST returned a non-list payload")
    rows = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, list) or len(raw) < 12:
            raise ValueError(f"Binance REST kline {index} is malformed")
        close_time = int(raw[6])
        if close_time >= now_ms:
            continue
        rows.append({
            "timestamp": int(raw[0]),
            "quote_volume": float(raw[7]),
            "num_trades": int(raw[8]),
            "taker_buy_base": float(raw[9]),
            "taker_buy_quote": float(raw[10]),
        })
    if len(rows) != limit:
        raise ValueError(f"Binance REST returned {len(rows)} closed rows; expected {limit}")
    return rows


def reconcile_rest(
    dataset: dict[str, Any],
    *,
    rest_rows: list[dict[str, Any]],
    fields: tuple[str, ...] = DEFAULT_REST_FIELDS,
    tolerance: float = 0.0,
    expected_count: int | None = None,
) -> dict[str, Any]:
    local = {row["timestamp"]: row["extras"] for row in dataset["rows"]}
    compared = 0
    mismatches = []
    missing_local = []
    for remote in rest_rows:
        timestamp = remote["timestamp"]
        if timestamp not in local:
            missing_local.append(timestamp)
            continue
        compared += 1
        extras = local[timestamp]
        for field in fields:
            left, right = extras.get(field), remote.get(field)
            if field == "num_trades":
                matches = _nonnegative_integer(left) and int(left) == int(right)
            else:
                matches = _finite_number(left) and math.isclose(float(left), float(right), rel_tol=tolerance, abs_tol=tolerance)
            if not matches:
                mismatches.append({"timestamp": timestamp, "field": field, "local": left, "rest": right})
    count_mismatch = (expected_count is not None and len(rest_rows) != expected_count)
    status = "passed" if (compared and not mismatches and not missing_local
                           and not count_mismatch) else "failed"
    return {
        "status": status,
        "sample_count": len(rest_rows),
        "expected_sample_count": expected_count,
        "sample_count_matches": not count_mismatch,
        "compared_count": compared,
        "missing_local_count": len(missing_local),
        "missing_local_timestamps": missing_local[:100],
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:100],
        "fields": list(fields),
    }


def inspect_snapshot(
    payload: Any,
    *,
    required_fields: tuple[str, ...] = DEFAULT_REQUIRED_FIELDS,
    min_coverage: float = 1.0,
    rest_fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    max_age_bars: int | None = None,
    as_of_ms: int | None = None,
    formula_check: bool = True,
) -> dict[str, Any]:
    datasets = normalize_snapshot(payload)
    reports = []
    for dataset in datasets:
        report = inspect_dataset(
            dataset,
            required_fields=required_fields,
            min_coverage=min_coverage,
            max_age_bars=max_age_bars,
            as_of_ms=as_of_ms,
            formula_check=formula_check,
        )
        if rest_fetcher is not None:
            try:
                report["rest_reconciliation"] = reconcile_rest(
                    dataset, rest_rows=rest_fetcher(dataset["pair"], dataset["timeframe"])
                )
            except Exception as exc:  # report the dataset, never hide an audit failure
                report["rest_reconciliation"] = {"status": "error", "error_type": type(exc).__name__}
            if report["rest_reconciliation"]["status"] != "passed":
                report["errors"].append("rest_reconciliation")
            report["ok"] = not report["errors"]
        reports.append(report)
    snapshot_errors = ["empty_snapshot"] if not reports else []
    errors = sum(len(report["errors"]) for report in reports) + len(snapshot_errors)
    return {
        "method": METHOD,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "policy": {"required_fields": list(required_fields), "min_coverage": min_coverage,
                   "max_age_bars": max_age_bars, "as_of_ms": as_of_ms,
                   "formula_check": formula_check},
        "dataset_count": len(reports),
        "failed_dataset_count": sum(not item["ok"] for item in reports),
        "successful_dataset_count": sum(item["ok"] for item in reports),
        "snapshot_scope": payload.get("snapshot_scope", "offline_snapshot") if isinstance(payload, dict) else "offline_snapshot",
        "ok": errors == 0,
        "error_count": errors,
        "errors": snapshot_errors,
        "datasets": reports,
    }


def read_database_snapshot(*, dsn: str, schema: str, pairs: list[str] | None = None,
                           timeframes: list[str] | None = None, window_bars: int | None = 750,
                           as_of_ms: int | None = None, timeout_seconds: float = 10,
                           policies: dict | None = None) -> dict[str, Any]:
    """Read indexed windows without initialization, repair or candle writes."""
    return read_database_windows(dsn=dsn, schema=schema, pairs=pairs, timeframes=timeframes,
                                 window_bars=window_bars, as_of_ms=as_of_ms,
                                 timeout_seconds=timeout_seconds, policies=policies)


def persist_report(*, dsn: str, schema: str, key: str, report: dict[str, Any]) -> None:
    import psycopg
    from psycopg import sql
    from psycopg.types.json import Jsonb

    with psycopg.connect(dsn, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
            conn.execute("INSERT INTO documents (key,payload) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET payload=EXCLUDED.payload,updated_at=CURRENT_TIMESTAMP",
                         (key, Jsonb(report)))


def _write_json(path: Path, payload: Any) -> None:
    atomic_write_json(path, _json_safe(payload))


def compact_status(report: dict[str, Any], *, cycles: int, interval: float,
                   last_error: str | None = None) -> dict[str, Any]:
    """Small, monitor-friendly projection of a full audit report."""
    datasets = []
    for dataset in report.get("datasets", []):
        tail = dataset.get("tail") or {}
        datasets.append({
            "identity": [dataset.get(name) for name in IDENTITY_FIELDS],
            "row_count": dataset.get("row_count"),
            "gap_count": dataset.get("gap_count"),
            "missing_closed_rows": (dataset.get("window_coverage") or {}).get("missing_closed_rows"),
            "read_error": dataset.get("read_error"),
            "duplicate_timestamp_count": dataset.get("duplicate_timestamp_count"),
            "tail_passes": tail.get("passes"),
            "errors": list(dataset.get("errors") or []),
            "flow_formula_status": (dataset.get("flow_formula") or {}).get("status"),
            "policy": dataset.get("policy"), "check_window": dataset.get("check_window"),
            "latest_observed_timestamp": dataset.get("latest_observed_timestamp"),
            "latest_final_closed_timestamp": dataset.get("latest_final_closed_timestamp"),
        })
    return {
        "method": METHOD,
        "pid": os.getpid(),
        "source": report.get("source"),
        "snapshot_scope": report.get("snapshot_scope"),
        "exchange_time_ms": report.get("exchange_time_ms"),
        "cycles": cycles,
        "interval_seconds": interval,
        "ok": bool(report.get("ok")),
        "error_count": int(report.get("error_count") or 0),
        "dataset_count": int(report.get("dataset_count") or 0),
        "row_count": sum(d["row_count"] or 0 for d in datasets),
        "gap_count": sum(d["gap_count"] or 0 for d in datasets),
        "missing_closed_rows": sum(d["missing_closed_rows"] or 0 for d in datasets),
        "duplicate_timestamp_count": sum(d["duplicate_timestamp_count"] or 0 for d in datasets),
        "last_error": last_error or report.get("last_error"),
        **({"source_error": report["source_error"]} if report.get("source_error") else {}),
        "started_at_utc": report.get("started_at_utc"),
        "finished_at_utc": report.get("finished_at_utc"),
        "last_success_at_utc": report.get("last_success_at_utc"),
        "failed_dataset_count": report.get("failed_dataset_count", 0),
        "successful_dataset_count": report.get("successful_dataset_count", 0),
        "datasets": datasets,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def audit_once(args: argparse.Namespace, *, dsn: str | None = None) -> dict[str, Any]:
    """Run one audit using already-parsed arguments."""
    require_integrity_monitor_gate()
    public = source_name(args) == PUBLIC_SOURCE
    if dsn is None and not public and (not args.input or args.persist):
        dsn = database_url()
    required = tuple(args.required_fields or DEFAULT_REQUIRED_FIELDS)
    policies = load_policies(getattr(args, "dataset_policy", None))
    as_of_ms = args.as_of_ms
    max_age_bars = args.max_age_bars
    if public:
        from packages.market_data.binance import PublicDataUnavailable
        from tools.candle_integrity_public import read_public_snapshot

        try:
            payload = asyncio.run(read_public_snapshot(window_bars=args.window_bars))
        except PublicDataUnavailable as exc:
            # 时间、合约表或 24 小时行情失败时，没有可供检查的窗口。
            payload = {"snapshot_scope": PUBLIC_SOURCE, "exchange_time_ms": None,
                       "datasets": [], "source_error": exc.diagnostic()}
        as_of_ms = payload["exchange_time_ms"]
        # The public adapter exposes trade totals but no local order-flow columns.
        required = ("quote_volume", "num_trades")
        if max_age_bars is None:
            max_age_bars = 1
    elif args.input:
        payload = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        if not dsn:
            raise ValueError("QUANT_DATABASE_URL is not configured")
        payload = read_database_snapshot(dsn=dsn, schema=args.schema, pairs=args.pairs,
                                         timeframes=args.timeframes,
                                         window_bars=None if getattr(args, "full_history", False) else getattr(args, "window_bars", 750),
                                         as_of_ms=args.as_of_ms,
                                         timeout_seconds=getattr(args, "query_timeout", 10), policies=policies)
    for dataset in payload.get("datasets", []) if isinstance(payload, dict) else payload:
        identity = tuple(dataset.get(name) for name in IDENTITY_FIELDS)
        if identity in policies:
            dataset["policy"] = policies[identity]
    rest_fetcher = (lambda pair, timeframe: fetch_rest_klines(
        pair, timeframe, limit=args.rest_limit,
    )) if args.rest else None
    report = inspect_snapshot(
        payload,
        required_fields=required,
        min_coverage=args.min_coverage,
        rest_fetcher=rest_fetcher,
        max_age_bars=max_age_bars,
        as_of_ms=as_of_ms,
        formula_check=not (args.no_formula_check or public),
    )
    report["source"] = source_name(args)
    if public:
        report["exchange_time_ms"] = as_of_ms
        if payload.get("source_error"):
            report["source_error"] = payload["source_error"]
            report["last_error"] = payload["source_error"]["code"]
            if not report["dataset_count"]:
                report["errors"] = ["public_source_unavailable"]
            report["ok"] = False
    if args.output and not getattr(args, "watch", False):
        _write_json(args.output, report)
    if args.persist:
        if not dsn:
            raise ValueError("--persist requires QUANT_DATABASE_URL")
        persist_report(dsn=dsn, schema=args.schema, key=args.document_key, report=report)
    return report


def run_watch(args: argparse.Namespace, *, dsn: str | None = None, cycles: int | None = None,
              audit: Callable[[], dict[str, Any]] | None = None,
              sleep: Callable[[float], None] = time.sleep) -> int:
    """Re-audit on an interval and publish a status document each cycle."""
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise ValueError("--interval must be positive")
    source = source_name(args)
    audit = audit or (lambda: audit_once(args, dsn=dsn))
    completed = 0
    last_success = None
    if args.status_document and args.status_document.exists():
        with suppress(OSError, ValueError):
            previous = json.loads(args.status_document.read_text(encoding="utf-8"))
            if isinstance(previous, dict) and previous.get("source") == source:
                last_success = previous.get("last_success_at_utc")
    while cycles is None or completed < cycles:
        start_clock = time.monotonic()
        last_error = None
        started = datetime.now(timezone.utc).isoformat()
        try:
            report = audit()
        except Exception as exc:  # a failed cycle must stay visible, not silent
            last_error = f"{type(exc).__name__}"
            report = {"method": METHOD, "ok": False, "error_count": 1, "dataset_count": 0, "datasets": [],
                      "errors": ["audit_failed"], "last_error": last_error}
        candidate_success = report.get("generated_at_utc") or datetime.now(timezone.utc).isoformat()
        report.update(source=source, started_at_utc=started,
                      finished_at_utc=datetime.now(timezone.utc).isoformat(),
                      last_success_at_utc=candidate_success if report.get("ok") else last_success)
        if getattr(args, "output", None):
            try:
                _write_json(args.output, report)
            except (OSError, ValueError, TypeError):
                last_error = "report_publication_failed"
                report["ok"] = False
                report["last_success_at_utc"] = last_success
                report["last_error"] = last_error
                report["error_count"] = int(report.get("error_count") or 0) + 1
                report.setdefault("errors", []).append(last_error)
        # 巡检结果与状态文件写入分开记录。已成功发布的报告不能因心跳写入失败而丢失。
        if report.get("ok"):
            last_success = candidate_success
        completed += 1
        status = compact_status(report, cycles=completed, interval=args.interval,
                                last_error=last_error)
        if args.status_document:
            try:
                _write_json(args.status_document, status)
            except (OSError, ValueError, TypeError):
                # stdout remains the independent structured heartbeat if the
                # status disk is unavailable. Do not abandon future cycles.
                status.update(ok=False, last_error="status_publication_failed",
                              last_success_at_utc=last_success)
                status["error_count"] += 1
        # Keep the per-series detail in the atomic status file, not the service log.
        if source == PUBLIC_SOURCE and args.status_document:
            status.pop("datasets")
        print(json.dumps(status, ensure_ascii=False), flush=True)
        if cycles is not None and completed >= cycles:
            return 0 if status["ok"] else 1
        delay = args.interval - (time.monotonic() - start_clock)
        sleep(delay if delay > 0 else args.interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--input", type=Path, help="offline JSON snapshot")
    inputs.add_argument("--binance-public", action="store_true",
                        help="read only live public USD-M trade and mark candles")
    parser.add_argument("--schema", default="quant")
    parser.add_argument("--pair", action="append", dest="pairs")
    parser.add_argument("--timeframe", action="append", dest="timeframes")
    parser.add_argument("--window-bars", type=int, help="bars per series (public 48, PostgreSQL 750)")
    parser.add_argument("--full-history", action="store_true", help="explicit exhaustive historical audit")
    parser.add_argument("--query-timeout", type=float, default=10, help="per-dataset PostgreSQL timeout seconds")
    parser.add_argument("--dataset-policy", type=Path, help="explicit dataset roles, sources and requirements")
    parser.add_argument("--required-field", action="append", dest="required_fields",
                        help="extras field required on every row; may be repeated")
    parser.add_argument("--min-coverage", type=float, default=1.0)
    parser.add_argument("--max-age-bars", type=int,
                        help="fail datasets whose final closed bar is older than this many bars")
    parser.add_argument("--as-of-ms", type=int,
                        help="observation time for deterministic tail checks")
    parser.add_argument("--rest", action="store_true", help="explicitly request Binance REST samples")
    parser.add_argument("--rest-limit", type=int, default=10,
                        help="number of closed REST bars to reconcile (1-1500)")
    parser.add_argument("--output", type=Path, help="write report JSON locally")
    parser.add_argument("--persist", action="store_true", help="write report to PostgreSQL documents")
    parser.add_argument("--document-key", default="candle_integrity/latest.json")
    parser.add_argument("--no-formula-check", action="store_true", dest="no_formula_check",
                        help="audit coverage/gaps only; skip derived-formula reconciliation")
    parser.add_argument("--watch", action="store_true",
                        help="re-audit on an interval instead of exiting after one run")
    parser.add_argument("--interval", type=float, default=300.0,
                        help="seconds between audits in --watch mode")
    parser.add_argument("--status-document", type=Path,
                        help="JSON status document refreshed every --watch cycle")
    parser.add_argument("--max-cycles", type=int,
                        help="stop after this many cycles (testing and one-shot batches)")
    args = parser.parse_args(argv)
    try:
        if args.window_bars is None:
            args.window_bars = 48 if args.binance_public else 750
        if args.binance_public and (
            args.persist or args.rest or args.full_history or args.as_of_ms is not None
            or args.dataset_policy or args.required_fields or args.pairs or args.timeframes
            or args.window_bars > 200
        ):
            raise ValueError("unsupported public audit options")
        if args.window_bars < 1 or args.query_timeout <= 0:
            raise ValueError("window bars and query timeout must be positive")
        if not 0 <= args.min_coverage <= 1:
            raise ValueError("--min-coverage must be between 0 and 1")
        if args.max_age_bars is not None and args.max_age_bars < 0:
            raise ValueError("--max-age-bars must be non-negative")
        if args.as_of_ms is not None and args.as_of_ms < 0:
            raise ValueError("--as-of-ms must be non-negative")
        if not 1 <= args.rest_limit <= 1500:
            raise ValueError("--rest-limit must be between 1 and 1500")
        if args.max_cycles is not None and args.max_cycles < 1:
            raise ValueError("--max-cycles must be positive")
        if args.watch:
            if args.binance_public:
                with public_watch_lock():
                    return run_watch(args, cycles=args.max_cycles)
            return run_watch(args, cycles=args.max_cycles)
        report = audit_once(args)
        print(json.dumps({"method": METHOD, "source": report["source"], "ok": report["ok"],
                          "dataset_count": report["dataset_count"], "error_count": report["error_count"],
                          **({"source_error": report["source_error"]} if report.get("source_error") else {}),
                          "output": str(args.output) if args.output else None}, ensure_ascii=False))
        return 0 if report["ok"] else 1
    except BlockingIOError:
        print("Public candle watcher already running.", file=sys.stderr)
        return 1
    except IntegrityGateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"Candle integrity audit failed ({type(exc).__name__}); verify local input/configuration.", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Candle integrity audit failed ({type(exc).__name__}); no candle writes were attempted.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
