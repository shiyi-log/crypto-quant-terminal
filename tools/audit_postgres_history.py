"""Audit the observed candle history of a pinned local PostgreSQL cluster.

Run from the project root with python -m tools.audit_postgres_history.
No repair, persistence, fallback to another configuration, or exchange calls.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from itertools import groupby
import json
from pathlib import Path

from dotenv import dotenv_values
import psycopg
from psycopg.conninfo import conninfo_to_dict

from tools.check_candle_integrity import require_integrity_monitor_gate, timeframe_milliseconds


def connection_settings(path: Path) -> dict:
    raw = dotenv_values(path, interpolate=False).get("QUANT_DATABASE_URL")
    if not raw:
        raise ValueError("missing database configuration")
    params = conninfo_to_dict(raw)
    if (
        params.get("host") != "127.0.0.1"
        or params.get("port") != "5433"
        or not params.get("dbname")
        or not params.get("user")
        or set(params) - {"host", "port", "user", "password", "dbname"}
    ):
        raise ValueError("expected explicit local PostgreSQL configuration")
    return params


def require_identity(expected: str, actual: str, mode: str) -> None:
    if not expected.isdecimal() or expected != actual or mode != "on":
        raise RuntimeError("unexpected cluster or transaction mode")


def inspect_series(key, rows, metadata):
    """Count missing slots inside the observed range, never infer a listing date."""
    step = timeframe_milliseconds(key[3])
    first = last = previous_aligned = None
    total = duplicates = misaligned = missing = not_closed = invalid = 0
    gaps = []
    for timestamp, closed, valid in rows:
        if first is None:
            first = timestamp
        total += 1
        not_closed += closed is not True
        invalid += valid is not True
        duplicates += timestamp == last
        last = timestamp
        if timestamp % step:
            misaligned += 1
            continue
        if previous_aligned is not None and timestamp > previous_aligned + step:
            start = previous_aligned + step
            gaps.append([start, timestamp])
            missing += (timestamp - start) // step
        previous_aligned = timestamp
    matches = metadata == (total, first, last)
    return dict(
        identity=key,
        rows=total,
        first_ms=first,
        last_ms=last,
        duplicates=duplicates,
        misaligned=misaligned,
        not_closed=not_closed,
        invalid_ohlcv=invalid,
        gaps=gaps,
        missing=missing,
        metadata_matches=matches,
        ok=bool(
            total and matches and not (duplicates or misaligned or missing or not_closed or invalid)
        ),
    )


def audit(env_file, expected):
    require_integrity_monitor_gate()
    params = connection_settings(env_file)
    with psycopg.connect(
        **params,
        hostaddr="127.0.0.1",
        connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=15000 -c lock_timeout=2000",
    ) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        identity, mode = conn.execute(
            "SELECT system_identifier::text, current_setting('transaction_read_only') "
            "FROM pg_catalog.pg_control_system()"
        ).fetchone()
        require_identity(expected, identity, mode)
        metadata = {
            r[:5]: r[5:]
            for r in conn.execute("""
            SELECT exchange, market, pair, timeframe, candle_type, rows, first_timestamp, last_timestamp
            FROM quant.candle_datasets
        """)
        }
        results = []
        with conn.cursor("candle_history") as cursor:
            cursor.execute("""
                SELECT exchange, market, pair, timeframe, candle_type, timestamp,
                       extras->'closed' = 'true'::jsonb,
                       low > 0 AND high < 'Infinity'::float8 AND low <= high
                       AND open BETWEEN low AND high AND close BETWEEN low AND high
                       AND volume >= 0 AND volume < 'Infinity'::float8
                FROM quant.candles
                ORDER BY exchange, market, pair, timeframe, candle_type, timestamp
            """)
            for key, series in groupby(cursor, lambda r: r[:5]):
                results.append(
                    inspect_series(key, (r[5:] for r in series), metadata.pop(key, None))
                )
        conn.rollback()
    return dict(
        source="postgresql_local_5433",
        read_only=True,
        cluster_verified=True,
        scope="observed_series_internal_slots_only",
        gap_bounds="start_inclusive_end_exclusive_ms",
        checked_at=datetime.now(timezone.utc).isoformat(),
        ok=bool(results and not metadata and all(r["ok"] for r in results)),
        rows=sum(r["rows"] for r in results),
        datasets=len(results),
        metadata_only=list(metadata),
        missing=sum(r["missing"] for r in results),
        series=results,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument(
        "--system-id", required=True, help="expected identifier from pg_controldata"
    )
    args = parser.parse_args(argv)
    try:
        report = audit(args.env_file, args.system_id)
    except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
