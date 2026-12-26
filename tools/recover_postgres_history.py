#!/usr/bin/env python3
"""Recover the pinned 126 Binance candle series into the isolated 55433 cluster.

The tool has no configurable database target. It verifies the named Docker
cluster and port before each write, downloads only public REST klines, records a
row-key rollback journal before commit, and derives orderflow mirrors from the
matching futures rows.
"""

from __future__ import annotations

import argparse
from array import array
import asyncio
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Iterable

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.market_data.binance import (  # noqa: E402
    AiohttpPublicTransport,
    BinanceUsdMSource,
    PublicDataUnavailable,
)
from packages.market_data.models import INTERVAL_MS, Candle  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TARGET_FILE = ROOT / "database/runtime/quant-history-recovery-20261219.json"


def _local_target(path: Path) -> tuple[Path, str]:
    """Keep the mounted volume name and pinned cluster identity out of releases."""
    target = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(target, dict) or set(target) != {"volume", "system_identifier"}:
        raise ValueError("invalid recovery target configuration")
    volume, identifier = target["volume"], target["system_identifier"]
    if (
        not isinstance(volume, str) or not volume.strip() or volume in {".", ".."}
        or "/" in volume or not volume.isprintable()
        or not isinstance(identifier, str) or not identifier.isascii() or not identifier.isdecimal()
        or not 0 < int(identifier) < 2**64
    ):
        raise ValueError("invalid recovery volume or PostgreSQL system identifier")
    return Path("/Volumes") / volume / "quant-history-recovery-20261219", identifier


try:
    RECOVERY_ROOT, SYSTEM_ID = _local_target(TARGET_FILE)
except FileNotFoundError:
    # Allow offline manifest and row validation without a configured recovery host.
    RECOVERY_ROOT, SYSTEM_ID = ROOT / "database/runtime/unconfigured-recovery", ""


EVIDENCE = RECOVERY_ROOT / "evidence"
SOURCE = EVIDENCE / "source"
MANIFEST_PATH = EVIDENCE / "recovery_manifest.json"
BASELINE_PATH = EVIDENCE / "recovery_baseline.json"
BASELINE_DUMP = EVIDENCE / "pre-recovery-quant-schema.dump"
JOURNAL_PATH = EVIDENCE / "inserted-keys.jsonl"
REPORT_PATH = EVIDENCE / "recovery_report.json"
STATUS_PATH = EVIDENCE / "incremental_status.json"
CHECKSUM_PATH = EVIDENCE / "recovery-artifacts.sha256"
LOCK_PATH = RECOVERY_ROOT / "recovery.lock"
CONTAINER = "quant-history-recovery-20261219"
DOCKER = "/usr/local/bin/docker"
DATABASE = "quant_terminal"
HOST = "127.0.0.1"
PORT = 55433
SOURCE_KEY = "binance_usdm_public_recovery_20261219"
USER_MINUTE_START_MS = 1_796_947_200_000  # 2026-12-11T00:00:00Z
PAGE_SIZE = 1500
REQUEST_SPACING_SECONDS = 0.4
RECOVERY_IDENTITIES = ("exchange", "market", "pair", "timeframe", "candle_type")
BASE_TYPES = {"futures", "mark"}


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def _atomic_json(path: Path, payload: Any) -> None:
    if path.is_relative_to(RECOVERY_ROOT):
        _ensure_evidence_volume_mounted()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(_json_bytes(payload))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_recovery_checksums(*, verified_journal: str) -> None:
    """Refresh a digest list for recovery evidence that changes over time."""
    _ensure_evidence_volume_mounted()
    paths = (
        MANIFEST_PATH, BASELINE_PATH, BASELINE_DUMP, JOURNAL_PATH,
        EVIDENCE / "recovery_canary.json", REPORT_PATH,
        EVIDENCE / "verification.json", STATUS_PATH,
        EVIDENCE / "rollback_intent.json", EVIDENCE / "rollback_result.json",
    )
    digests = {path.name: _sha256(path) for path in paths if path.is_file()}
    _verified_baseline(digests)
    if digests.get(JOURNAL_PATH.name) != verified_journal:
        raise RuntimeError("rollback journal changed during verification")
    lines = [f"{digest}  {name}" for name, digest in digests.items()]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{CHECKSUM_PATH.name}.", dir=EVIDENCE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, CHECKSUM_PATH)
        directory_fd = os.open(EVIDENCE, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def build_manifest() -> dict[str, Any]:
    """Bind the 126 identities to preserved historical evidence and user scope."""
    reconciliation = json.loads((SOURCE / "reconciliation.json").read_text())
    report = json.loads((SOURCE / "candle_integrity_report.json").read_text())
    targets = [tuple(row) for row in reconciliation["old_series_absent_from_rebuild"]]
    observed = {}
    for item in report["datasets"]:
        key = tuple(item[name] for name in RECOVERY_IDENTITIES)
        observed[key] = item
    series = []
    for identity in sorted(targets):
        interval = identity[3]
        if interval not in INTERVAL_MS:
            raise ValueError(f"unsupported historical interval {interval}")
        if interval == "1m":
            origin_ms = USER_MINUTE_START_MS
            basis = "user_confirmed_2026-12-11T00:00:00Z"
            historical = None
        else:
            historical = observed.get(identity)
            if historical is None:
                raise ValueError(f"missing historical range evidence for {identity}")
            origin_ms = int(historical["first_timestamp"])
            basis = "candle_integrity_report_2026-11-23"
        symbol = identity[2].split("/", 1)[0] + "USDT"
        series.append({
            "identity": list(identity),
            "symbol": symbol,
            "interval_ms": INTERVAL_MS[interval],
            "origin_ms": origin_ms,
            "origin_basis": basis,
            "historical_rows": int(historical["row_count"]) if historical else None,
            "historical_last_ms": int(historical["last_timestamp"]) if historical else None,
            "historical_gap_count": int(historical["gap_count"]) if historical else None,
            "historical_missing_slots": sum(
                int(gap["missing_bars"]) for gap in historical["gaps"]
            ) if historical else None,
            "derive_from": list((*identity[:4], "futures")) if identity[4] == "orderflow" else None,
        })
    counts: dict[str, int] = {}
    for row in series:
        key = f"{row['identity'][3]}:{row['identity'][4]}"
        counts[key] = counts.get(key, 0) + 1
    expected = {
        "1d:futures": 19, "1d:orderflow": 2,
        "1h:futures": 17, "1h:mark": 20,
        "5m:futures": 17, "5m:orderflow": 17,
        "1m:futures": 17, "1m:orderflow": 17,
    }
    if len(series) != 126 or counts != expected:
        raise ValueError(f"recovery identity inventory mismatch: {counts}")
    if sum(row["historical_missing_slots"] or 0 for row in series) != 64_444:
        raise ValueError("historical gap total does not match preserved evidence")
    return {
        "version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "126 identities absent from the restored base dump",
        "source": "Binance USD-M public REST",
        "source_evidence": {
            "reconciliation_sha256": _sha256(SOURCE / "reconciliation.json"),
            "historical_report_sha256": _sha256(SOURCE / "candle_integrity_report.json"),
            "historical_report_generated_at_utc": report["generated_at_utc"],
        },
        "cutoff_rule": "end-exclusive floor(Binance server time / interval)",
        "orderflow_rule": "copy matching futures OHLCV, extras and source_key",
        "unresolved_1m_scope": "origin is user-confirmed 2026-12-11T00:00:00Z",
        "series": series,
    }


def load_or_create_manifest() -> dict[str, Any]:
    current = build_manifest()
    if MANIFEST_PATH.exists():
        saved = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        if saved.get("version") != 1 or saved.get("series") != current["series"]:
            raise RuntimeError("saved recovery manifest differs from preserved source evidence")
        if saved.get("source_evidence") != current["source_evidence"]:
            raise RuntimeError("source evidence changed after recovery manifest creation")
        return saved
    _atomic_json(MANIFEST_PATH, current)
    return current


def _docker_inspect() -> dict[str, Any]:
    result = subprocess.run(
        [DOCKER, "inspect", CONTAINER], check=True, capture_output=True, text=True,
    )
    container = json.loads(result.stdout)[0]
    if container.get("Name") != f"/{CONTAINER}" or not container.get("State", {}).get("Running"):
        raise RuntimeError("recovery PostgreSQL container is not the expected running container")
    binding = container.get("NetworkSettings", {}).get("Ports", {}).get("5432/tcp") or []
    if len(binding) != 1 or binding[0].get("HostIp") != HOST or binding[0].get("HostPort") != str(PORT):
        raise RuntimeError("recovery PostgreSQL is not bound only at the expected host endpoint")
    env = {}
    for item in container.get("Config", {}).get("Env", []):
        name, separator, value = item.partition("=")
        if separator:
            env[name] = value
    if not env.get("POSTGRES_USER") or (
        not env.get("POSTGRES_PASSWORD") and env.get("POSTGRES_HOST_AUTH_METHOD") != "trust"
    ):
        raise RuntimeError("recovery PostgreSQL credentials are unavailable")
    if env.get("POSTGRES_DB") != DATABASE:
        raise RuntimeError("recovery PostgreSQL database name differs from the pinned target")
    return {"user": env["POSTGRES_USER"], "password": env.get("POSTGRES_PASSWORD")}


def connect_recovery():
    import psycopg
    from psycopg.rows import dict_row

    credentials = _docker_inspect()
    conn = psycopg.connect(
        host=HOST, hostaddr=HOST, port=PORT, dbname=DATABASE,
        user=credentials["user"], password=credentials["password"],
        connect_timeout=10, row_factory=dict_row, autocommit=True,
    )
    row = conn.execute("""
        SELECT system_identifier::text AS system_identifier,
               current_setting('default_transaction_read_only') AS read_only,
               inet_server_port() AS server_port,
               current_database() AS database_name
        FROM pg_control_system()
    """).fetchone()
    if (
        row["system_identifier"] != SYSTEM_ID
        or row["read_only"] != "off"
        or row["server_port"] != 5432
        or row["database_name"] != DATABASE
    ):
        conn.close()
        raise RuntimeError("database identity or write mode differs from the isolated recovery target")
    return conn


def _target_predicate(identities: list[tuple[str, ...]], alias: str = "") -> tuple[str, list[str]]:
    prefix = f"{alias}." if alias else ""
    clauses = []
    params: list[str] = []
    for identity in identities:
        clauses.append("(" + " AND ".join(
            f"{prefix}{name}=%s" for name in RECOVERY_IDENTITIES
        ) + ")")
        params.extend(identity)
    return " OR ".join(clauses) if clauses else "FALSE", params


def _base_baseline(conn, *, exclude_recovery: bool = False,
                   identities: list[tuple[str, ...]] | None = None) -> dict[str, Any]:
    digest = hashlib.sha256()
    row_count = 0
    dataset_count = 0
    row_filter = " WHERE source_key IS DISTINCT FROM %s" if exclude_recovery else ""
    row_params = (SOURCE_KEY,) if exclude_recovery else ()
    with conn.transaction():
        with conn.cursor(name="recovery_baseline_candles") as cursor:
            cursor.execute("""
            SELECT exchange,market,pair,timeframe,candle_type,timestamp,
                   open,high,low,close,volume,extras,source_key
            FROM quant.candles
        """ + row_filter + """
            ORDER BY exchange,market,pair,timeframe,candle_type,timestamp
        """, row_params)
            for row in cursor:
                digest.update(_json_bytes(dict(row)))
                row_count += 1
    dataset_digest = hashlib.sha256()
    dataset_filter = ""
    dataset_params: list[str] = []
    if exclude_recovery:
        target_sql, dataset_params = _target_predicate(identities or [])
        dataset_filter = f" WHERE NOT ({target_sql})"
    for row in conn.execute("""
        SELECT exchange,market,pair,timeframe,candle_type,rows,first_timestamp,last_timestamp
        FROM quant.candle_datasets
    """ + dataset_filter + """
        ORDER BY exchange,market,pair,timeframe,candle_type
    """, dataset_params):
        dataset_digest.update(_json_bytes(dict(row)))
        dataset_count += 1
    return {
        "cluster_system_identifier": SYSTEM_ID,
        "database": DATABASE,
        "host_bind": f"{HOST}:{PORT}",
        "candle_rows": row_count,
        "candle_sha256": digest.hexdigest(),
        "dataset_rows": dataset_count,
        "dataset_sha256": dataset_digest.hexdigest(),
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _recorded_checksums() -> dict[str, str]:
    recorded = {}
    for line in CHECKSUM_PATH.read_text(encoding="utf-8").splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or name in recorded:
            raise RuntimeError("recovery checksum list is invalid")
        recorded[name] = digest
    return recorded


def _verified_baseline(digests: dict[str, str] | None = None) -> dict[str, Any]:
    raw = BASELINE_PATH.read_bytes()
    baseline_digest = hashlib.sha256(raw).hexdigest()
    saved = json.loads(raw)
    if not isinstance(saved, dict) or (
        saved.get("cluster_system_identifier") != SYSTEM_ID or saved.get("database") != DATABASE
    ):
        raise RuntimeError("recovery baseline is inconsistent with the target cluster")
    if digests is None:
        dump_digest = _sha256(BASELINE_DUMP) if BASELINE_DUMP.is_file() else None
    else:
        if digests.get(BASELINE_PATH.name) != baseline_digest:
            raise RuntimeError("recovery baseline changed while recording checksums")
        dump_digest = digests.get(BASELINE_DUMP.name)
    if not dump_digest or saved.get("dump_sha256") != dump_digest:
        raise RuntimeError("pre-recovery dump is missing or changed")
    if CHECKSUM_PATH.exists():
        recorded = _recorded_checksums()
        if (
            recorded.get(BASELINE_PATH.name) != baseline_digest
            or recorded.get(BASELINE_DUMP.name) != dump_digest
        ):
            raise RuntimeError("recovery baseline or dump differs from recorded checksums")
    return saved


def ensure_recovery_baseline(conn, manifest: dict[str, Any]) -> None:
    """Save a fresh dump and a hash baseline before the first recovery write."""
    if BASELINE_PATH.exists():
        saved = _verified_baseline()
        identities = [tuple(row["identity"]) for row in manifest["series"]]
        current = _base_baseline(conn, exclude_recovery=True, identities=identities)
        target_rows = conn.execute(
            "SELECT count(*) AS count FROM quant.candles WHERE source_key=%s", (SOURCE_KEY,)
        ).fetchone()["count"]
        if (
            target_rows < 0
            or current["candle_rows"] != saved["candle_rows"]
            or current["candle_sha256"] != saved["candle_sha256"]
            or current["dataset_rows"] != saved["dataset_rows"]
            or current["dataset_sha256"] != saved["dataset_sha256"]
        ):
            raise RuntimeError("recovery baseline is inconsistent with the target cluster")
        return
    if JOURNAL_PATH.exists():
        raise RuntimeError("rollback journal exists without a recovery baseline")
    current = _base_baseline(conn)
    if current["candle_rows"] != 74_387 or current["dataset_rows"] != 35:
        raise RuntimeError("restored database no longer matches the verified pre-recovery baseline")
    _create_pre_recovery_dump(conn.info.user)
    current["dump_path"] = str(BASELINE_DUMP)
    current["dump_sha256"] = _sha256(BASELINE_DUMP)
    _atomic_json(BASELINE_PATH, current)
    identities = [tuple(row["identity"]) for row in manifest["series"]]
    target_sql, target_params = _target_predicate(identities)
    existing = conn.execute(
        f"SELECT count(*) AS count FROM quant.candles WHERE {target_sql}", target_params
    ).fetchone()["count"]
    metadata = conn.execute(
        f"SELECT count(*) AS count FROM quant.candle_datasets WHERE {target_sql}", target_params
    ).fetchone()["count"]
    if existing or metadata:
        raise RuntimeError("target recovery identities already contain rows or metadata")


def _create_pre_recovery_dump(user: str) -> None:
    _ensure_evidence_volume_mounted()
    if BASELINE_DUMP.exists():
        raise RuntimeError("pre-recovery dump already exists without its baseline record")
    command = [DOCKER, "exec", CONTAINER, "pg_dump", "-U", user, "-d", DATABASE,
               "-Fc", "-n", "quant", "--no-owner", "--no-privileges"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    descriptor = os.open(BASELINE_DUMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        assert process.stdout is not None
        with os.fdopen(descriptor, "wb") as output:
            while block := process.stdout.read(1024 * 1024):
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        stderr = process.stderr.read() if process.stderr else b""
        code = process.wait()
        if code:
            BASELINE_DUMP.unlink(missing_ok=True)
            raise RuntimeError(f"pre-recovery pg_dump failed with exit code {code}: {stderr[:300]!r}")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def _rows_for_identity(conn, identity: tuple[str, ...], start: int, end: int) -> list[int]:
    rows = conn.execute("""
        SELECT timestamp,source_key FROM quant.candles
        WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
          AND timestamp >= %s AND timestamp < %s ORDER BY timestamp
    """, (*identity, start, end)).fetchall()
    if any(row["source_key"] != SOURCE_KEY for row in rows):
        raise RuntimeError(f"pre-existing non-recovery rows found for {identity}")
    return [int(row["timestamp"]) for row in rows]


def missing_ranges(start: int, end: int, step: int, present: Iterable[int]) -> list[tuple[int, int]]:
    """Return half-open contiguous ranges of missing aligned timestamps."""
    present_set = set(present)
    if start % step or end % step or end < start:
        raise ValueError("recovery time bounds are not aligned")
    result = []
    cursor = start
    missing_start = None
    while cursor < end:
        if cursor not in present_set:
            if missing_start is None:
                missing_start = cursor
        elif missing_start is not None:
            result.append((missing_start, cursor))
            missing_start = None
        cursor += step
    if missing_start is not None:
        result.append((missing_start, end))
    return result


def _derived_extras(candle: Candle) -> dict[str, Any]:
    extras: dict[str, Any] = {"closed": True}
    if candle.kind == "mark":
        return extras
    if candle.quote_volume is None or candle.trade_count is None:
        raise ValueError("public trade kline is missing quote volume or trade count")
    if candle.taker_buy_base is None or candle.taker_buy_quote is None:
        raise ValueError("public trade kline is missing taker-buy volumes")
    extras.update({
        "quote_volume": float(candle.quote_volume),
        "num_trades": candle.trade_count,
        "taker_buy_base": float(candle.taker_buy_base),
        "taker_buy_quote": float(candle.taker_buy_quote),
    })
    if candle.base_volume > 0:
        extras["flow_imbal_base"] = float(2 * candle.taker_buy_base / candle.base_volume - 1)
    if candle.quote_volume > 0:
        quote_flow = float(2 * candle.taker_buy_quote / candle.quote_volume - 1)
        extras["flow_imbal"] = quote_flow
        extras["flow_imbal_q"] = quote_flow
    return extras


def candle_row(identity: tuple[str, ...], candle: Candle) -> dict[str, Any]:
    if candle.is_closed is not True:
        raise ValueError("refusing to persist an open candle")
    step = INTERVAL_MS[identity[3]]
    if (
        candle.open_time_ms % step
        or candle.close_time_ms != candle.open_time_ms + step - 1
        or candle.symbol != identity[2].split("/", 1)[0] + "USDT"
        or candle.kind != ("mark" if identity[4] == "mark" else "trade")
    ):
        raise ValueError("public candle does not match the pinned recovery identity")
    return {
        "identity": identity,
        "timestamp": candle.open_time_ms,
        "open": float(candle.open),
        "high": float(candle.high),
        "low": float(candle.low),
        "close": float(candle.close),
        "volume": float(candle.base_volume),
        "extras": _derived_extras(candle),
        "source_key": SOURCE_KEY,
    }


def _valid_values(row: dict[str, Any]) -> None:
    values = [row[name] for name in ("open", "high", "low", "close", "volume")]
    if any(not math.isfinite(value) for value in values):
        raise ValueError("non-finite candle field")
    open_price, high, low, close, volume = values
    if low <= 0 or high < max(open_price, low, close) or low > min(open_price, high, close) or volume < 0:
        raise ValueError("invalid OHLCV values")


def _same_payload(existing: dict[str, Any], row: dict[str, Any]) -> bool:
    return all(existing[name] == row[name] for name in (
        "timestamp", "open", "high", "low", "close", "volume", "extras", "source_key",
    ))


class RollbackJournal:
    def __init__(self, path: Path, *, validated_hash=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND
        if validated_hash is None:
            flags |= os.O_CREAT | os.O_EXCL
            validated_hash = hashlib.sha256()
        self._hash = validated_hash
        self.handle = os.fdopen(os.open(path, flags, 0o600), "ab")

    @property
    def digest(self) -> str:
        return self._hash.hexdigest()

    def check_integrity(self) -> None:
        if not self.handle.closed:
            self.handle.flush()
        if _sha256(JOURNAL_PATH) != self.digest:
            raise RuntimeError("rollback journal changed during recovery")

    def write(self, record: dict[str, Any], *, durable: bool = False) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        raw = line.encode("utf-8")
        self.handle.write(raw)
        self._hash.update(raw)
        if durable:
            self.handle.flush()
            os.fsync(self.handle.fileno())

    def close(self) -> None:
        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.handle.close()


def _insert_rows(conn, journal: RollbackJournal, rows: list[dict[str, Any]], *, batch_id: str) -> int:
    if not rows:
        return 0
    from psycopg.types.json import Jsonb

    for row in rows:
        _valid_values(row)
    identity = rows[0]["identity"]
    if any(row["identity"] != identity for row in rows):
        raise ValueError("one insert batch cannot contain multiple identities")
    timestamps = [row["timestamp"] for row in rows]
    if timestamps != sorted(set(timestamps)):
        raise ValueError("insert batch contains duplicate or unordered timestamps")
    with conn.transaction():
        lock_key = int.from_bytes(
            hashlib.sha256((SYSTEM_ID + "|" + "|".join(identity)).encode()).digest()[:8],
            "big", signed=True,
        )
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
        existing_rows = conn.execute("""
            SELECT timestamp,open,high,low,close,volume,extras,source_key
            FROM quant.candles
            WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
              AND timestamp = ANY(%s)
            ORDER BY timestamp
        """, (*identity, timestamps)).fetchall()
        existing = {int(row["timestamp"]): dict(row) for row in existing_rows}
        pending = []
        for row in rows:
            stored = existing.get(row["timestamp"])
            if stored is None:
                pending.append(row)
            elif not _same_payload(stored, row):
                raise RuntimeError(f"conflicting target row at {identity} {row['timestamp']}")
        if not pending:
            return 0
        journal.write({
            "type": "batch_started", "batch_id": batch_id,
            "identity": identity, "count": len(pending),
            "payload_sha256": hashlib.sha256(b"".join(_json_bytes(row) for row in pending)).hexdigest(),
        })
        for row in pending:
            journal.write({"type": "inserted", "identity": identity,
                           "timestamp": row["timestamp"], "source_key": row["source_key"]})
        journal.write({"type": "commit_intent", "batch_id": batch_id}, durable=True)
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO quant.candles
                    (exchange,market,pair,timeframe,candle_type,timestamp,
                     open,high,low,close,volume,extras,source_key)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (exchange,market,pair,timeframe,candle_type,timestamp) DO NOTHING
            """, [(
                *row["identity"], row["timestamp"], row["open"], row["high"], row["low"],
                row["close"], row["volume"], Jsonb(row["extras"]), row["source_key"],
            ) for row in pending])
            if cursor.rowcount != len(pending):
                raise RuntimeError("concurrent recovery insert detected")
        _refresh_dataset(conn, identity)
    journal.write({"type": "batch_committed", "batch_id": batch_id,
                   "identity": identity, "count": len(pending)}, durable=True)
    return len(pending)


def _ensure_committed_rows_present(conn, manifest: dict[str, Any], journal_digest: str) -> None:
    """Refuse a resume when a previously committed journal key is missing."""
    batches = _committed_batches(manifest, journal_digest)
    for identity, entries in batches.items():
        for timestamps, _expected_digest in entries:
            if not timestamps:
                continue
            rows = conn.execute("""
                SELECT timestamp,source_key
                FROM quant.candles
                WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s
                  AND candle_type=%s AND timestamp = ANY(%s)
            """, (*identity, list(timestamps))).fetchall()
            present = {int(row["timestamp"]): row["source_key"] for row in rows}
            if any(timestamp not in present for timestamp in timestamps):
                raise RuntimeError(
                    f"committed recovery row is missing; independent reconciliation required for {identity}"
                )
            if any(present[timestamp] != SOURCE_KEY for timestamp in timestamps):
                raise RuntimeError(
                    f"committed recovery row source changed; independent reconciliation required for {identity}"
                )


def _refresh_dataset(conn, identity: tuple[str, ...]) -> None:
    conn.execute("""
        INSERT INTO quant.candle_datasets
            (exchange,market,pair,timeframe,candle_type,rows,first_timestamp,last_timestamp)
        SELECT %s,%s,%s,%s,%s,count(*),min(timestamp),max(timestamp)
        FROM quant.candles
        WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
        HAVING count(*) > 0
        ON CONFLICT (exchange,market,pair,timeframe,candle_type) DO UPDATE SET
            rows=excluded.rows, first_timestamp=excluded.first_timestamp,
            last_timestamp=excluded.last_timestamp, updated_at=CURRENT_TIMESTAMP
    """, (*identity, *identity))


class HistoryRestorer:
    def __init__(self, conn, journal: RollbackJournal, source: BinanceUsdMSource):
        self.conn = conn
        self.journal = journal
        self.source = source
        self.last_request = 0.0
        self.metrics: dict[str, Any] = {"requests": 0, "inserted_candles": 0, "inserted_mirrors": 0}
        self.pages = 0

    def _progress(self, identity: tuple[str, ...], *, mirror: bool) -> None:
        self.pages += 1
        if self.pages % 25 == 0:
            print(json.dumps({
                "event": "recovery_progress",
                "pages": self.pages,
                "identity": identity,
                "mirror": mirror,
                **self.metrics,
            }, ensure_ascii=False), flush=True)

    async def _request(self, *args, **kwargs) -> tuple[Candle, ...]:
        delay = REQUEST_SPACING_SECONDS - (time.monotonic() - self.last_request)
        if delay > 0:
            await asyncio.sleep(delay)
        self.last_request = time.monotonic()
        self.metrics["requests"] += 1
        return await self.source.candles(*args, **kwargs)

    async def recover_series(self, item: dict[str, Any], end: int) -> None:
        identity = tuple(item["identity"])
        if identity[4] == "orderflow":
            return
        start = int(item["origin_ms"])
        step = int(item["interval_ms"])
        present = _rows_for_identity(self.conn, identity, start, end)
        for range_start, range_end in missing_ranges(start, end, step, present):
            cursor = range_start
            while cursor < range_end:
                limit = min(PAGE_SIZE, (range_end - cursor) // step)
                page_end = cursor + limit * step
                candles = await self._request(
                    item["symbol"], identity[3], limit=limit,
                    mark_price=identity[4] == "mark",
                    now_ms=end,
                    start_time_ms=cursor,
                    end_time_ms=page_end - 1,
                )
                if len(candles) != limit:
                    raise RuntimeError(
                        f"public source returned {len(candles)} rows for {limit} expected "
                        f"at {identity} from {cursor}"
                    )
                rows = []
                expected = cursor
                for candle in candles:
                    row = candle_row(identity, candle)
                    if row["timestamp"] != expected or row["timestamp"] >= page_end:
                        raise RuntimeError(f"source page has a missing, duplicate or shifted bar for {identity}")
                    rows.append(row)
                    expected += step
                if expected != page_end:
                    raise RuntimeError(f"source page did not cover its complete requested range for {identity}")
                batch_id = f"{identity[2]}:{identity[3]}:{identity[4]}:{cursor}"
                inserted = _insert_rows(self.conn, self.journal, rows, batch_id=batch_id)
                self.metrics["inserted_candles"] += inserted
                self._progress(identity, mirror=False)
                cursor = page_end

    def mirror_orderflow(self, item: dict[str, Any], end: int) -> None:
        target = tuple(item["identity"])
        source_identity = tuple(item["derive_from"])
        start = int(item["origin_ms"])
        last_timestamp = None
        while True:
            params: list[Any] = [*source_identity, start, end]
            after = ""
            if last_timestamp is not None:
                after = " AND src.timestamp > %s"
                params.append(last_timestamp)
            params.extend(target)
            params.append(PAGE_SIZE)
            rows = self.conn.execute(f"""
                SELECT src.timestamp,src.open,src.high,src.low,src.close,src.volume,
                       src.extras,src.source_key
                FROM quant.candles src
                WHERE src.exchange=%s AND src.market=%s AND src.pair=%s
                  AND src.timeframe=%s AND src.candle_type=%s
                  AND src.timestamp >= %s AND src.timestamp < %s
                  {after}
                  AND NOT EXISTS (
                    SELECT 1 FROM quant.candles dst
                    WHERE dst.exchange=%s AND dst.market=%s AND dst.pair=%s
                      AND dst.timeframe=%s AND dst.candle_type=%s
                      AND dst.timestamp=src.timestamp
                  )
                ORDER BY src.timestamp LIMIT %s
            """, params).fetchall()
            if not rows:
                return
            batch = [{
                "identity": target,
                "timestamp": int(row["timestamp"]),
                "open": row["open"], "high": row["high"], "low": row["low"],
                "close": row["close"], "volume": row["volume"],
                "extras": dict(row["extras"] or {}), "source_key": row["source_key"],
            } for row in rows]
            last_timestamp = batch[-1]["timestamp"]
            batch_id = f"mirror:{target[2]}:{target[3]}:{last_timestamp}"
            inserted = _insert_rows(self.conn, self.journal, batch, batch_id=batch_id)
            self.metrics["inserted_mirrors"] += inserted
            self._progress(target, mirror=True)


def _acquire_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = LOCK_PATH.open("a")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def _run_source_evidence() -> dict[str, Any]:
    return {
        "source": "binance_usdm_public_rest",
        "source_key": SOURCE_KEY,
        "method": "official closed kline endpoints, no account routes",
        "history_origin": "recovery_manifest.json",
        "orderflow": "derived row-for-row from matching public trade klines",
    }


async def run_cycle(*, conn, journal: RollbackJournal, manifest: dict[str, Any],
                    make_baseline: bool, cycle_number: int) -> dict[str, Any]:
    if make_baseline:
        ensure_recovery_baseline(conn, manifest)
    _ensure_committed_rows_present(conn, manifest, journal.digest)
    server_time = await _get_server_time()
    series = manifest["series"]
    # Per interval, use the same exchange-time cutoff for every symbol and type.
    interval_steps = sorted({int(row["interval_ms"]) for row in series})
    cutoff_by_step = {step: server_time - server_time % step for step in interval_steps}
    async with AiohttpPublicTransport(timeout_seconds=15, retries=0) as transport:
        source = BinanceUsdMSource(transport)
        restorer = HistoryRestorer(conn, journal, source)
        for item in series:
            step = int(item["interval_ms"])
            end = max(cutoff_by_step[step], int(item["origin_ms"]))
            await restorer.recover_series(item, end)
        for item in series:
            if item["identity"][4] == "orderflow":
                step = int(item["interval_ms"])
                end = max(cutoff_by_step[step], int(item["origin_ms"]))
                restorer.mirror_orderflow(item, end)
        for item in series:
            _refresh_dataset(conn, tuple(item["identity"]))
        await source.aclose()
    report = {
        "version": 1,
        "cycle": cycle_number,
        "status": "write_complete",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "binance_server_time_ms": server_time,
        "cutoff_by_interval_ms": {str(step): cutoff for step, cutoff in cutoff_by_step.items()},
        "expected_series": len(series),
        "expected_base_series": sum(row["identity"][4] in BASE_TYPES for row in series),
        "expected_orderflow_series": sum(row["identity"][4] == "orderflow" for row in series),
        **restorer.metrics,
        **_run_source_evidence(),
    }
    return report


async def _get_server_time() -> int:
    async with AiohttpPublicTransport(timeout_seconds=15, retries=0) as transport:
        source = BinanceUsdMSource(transport)
        try:
            return await source.server_time()
        finally:
            await source.aclose()


def _check_trade_extras(row: dict[str, Any]) -> bool:
    extras = row.get("extras") or {}
    if extras.get("closed") is not True:
        return False
    values = ("quote_volume", "taker_buy_base", "taker_buy_quote")
    if any(name not in extras for name in values):
        return False
    try:
        quote = float(extras["quote_volume"])
        buy_base = float(extras["taker_buy_base"])
        buy_quote = float(extras["taker_buy_quote"])
        trades = extras["num_trades"]
    except (TypeError, ValueError, KeyError, OverflowError):
        return False
    if (
        not all(math.isfinite(value) and value >= 0 for value in (quote, buy_base, buy_quote))
        or type(trades) is not int or trades < 0
        or buy_base > row["volume"] or buy_quote > quote
    ):
        return False
    if quote > 0:
        expected_quote = 2 * buy_quote / quote - 1
        if not math.isclose(float(extras.get("flow_imbal", math.nan)), expected_quote,
                            rel_tol=1e-10, abs_tol=1e-10):
            return False
        if not math.isclose(float(extras.get("flow_imbal_q", math.nan)), expected_quote,
                            rel_tol=1e-10, abs_tol=1e-10):
            return False
    if row["volume"] > 0:
        expected_base = 2 * buy_base / row["volume"] - 1
        if not math.isclose(float(extras.get("flow_imbal_base", math.nan)), expected_base,
                            rel_tol=1e-10, abs_tol=1e-10):
            return False
    return True


def _committed_batches(manifest: dict[str, Any], verified_journal: str):
    """Index compact timestamp lists for committed batches, excluding rolled-back canaries."""
    batches = {tuple(item["identity"]): [] for item in manifest["series"]}
    journal_hash = hashlib.sha256()

    def records(handle):
        for raw in handle:
            journal_hash.update(raw)
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise RuntimeError("invalid recovery journal record")
            yield record

    with JOURNAL_PATH.open("rb") as handle:
        entries = records(handle)
        metadata = next(entries, {})
        if (
            metadata.get("type") != "metadata" or metadata.get("version") != 1
            or metadata.get("cluster_system_identifier") != SYSTEM_ID
            or metadata.get("source_key") != SOURCE_KEY
        ):
            raise RuntimeError("recovery journal metadata differs from the target")
        for batch in entries:
            batch_id, count = batch.get("batch_id"), batch.get("count")
            identity = batch.get("identity")
            if (
                batch.get("type") != "batch_started" or not isinstance(batch_id, str)
                or not batch_id or type(count) is not int or not 0 < count <= PAGE_SIZE
                or not isinstance(identity, list) or not all(isinstance(s, str) for s in identity)
                or tuple(identity) not in batches or not isinstance(batch.get("payload_sha256"), str)
            ):
                raise RuntimeError("invalid recovery journal batch")
            timestamps = array("q")
            for _ in range(count):
                key = next(entries, {})
                timestamp = key.get("timestamp")
                if (
                    key.get("type") != "inserted" or key.get("identity") != identity
                    or key.get("source_key") != SOURCE_KEY or type(timestamp) is not int
                    or not 0 <= timestamp < 2**63 or (timestamps and timestamp <= timestamps[-1])
                ):
                    raise RuntimeError("invalid recovery batch key")
                timestamps.append(timestamp)
            intent, committed = next(entries, {}), next(entries, {})
            if (
                intent.get("type") != "commit_intent" or intent.get("batch_id") != batch_id
                or committed.get("type") != "batch_committed"
                or committed.get("batch_id") != batch_id or committed.get("count") != count
                or committed.get("identity") != identity
            ):
                raise RuntimeError("unconfirmed recovery batch requires independent reconciliation")
            # 演练批次的内层事务提交后，外层事务会回滚，不能当作正式写入。
            if batch_id == "transactional-canary":
                rollback = next(entries, {})
                if (
                    count != 1 or rollback.get("type") != "canary_rolled_back"
                    or rollback.get("identity") != identity
                    or rollback.get("timestamp") != timestamps[0]
                ):
                    raise RuntimeError("unconfirmed canary rollback requires independent reconciliation")
                continue
            batches[tuple(identity)].append((timestamps, batch["payload_sha256"]))
    if journal_hash.hexdigest() != verified_journal:
        raise RuntimeError("rollback journal changed while loading recovery batches")
    return batches


def verify_recovery(conn, manifest: dict[str, Any], cutoff_by_step: dict[int, int],
                    verified_journal: str | None = None) -> dict[str, Any]:
    """Check every expected timestamp, field, mirror and metadata row."""
    if verified_journal is None:
        verified_journal = _validate_rollback_journal(manifest).hexdigest()
    batches = _committed_batches(manifest, verified_journal)
    failures = []
    summaries = []
    expected_total = 0
    actual_total = 0
    for series_number, item in enumerate(manifest["series"], 1):
        identity = tuple(item["identity"])
        step = int(item["interval_ms"])
        start = int(item["origin_ms"])
        end = max(int(cutoff_by_step[step]), start)
        expected_count = (end - start) // step
        expected_total += expected_count
        # 仅为当前序列展开键索引，支持补缺批次交错，复用下面同一游标读到的行。
        by_timestamp = {}
        batch_hashes = []
        for timestamps, expected_digest in batches.pop(identity):
            payload = hashlib.sha256()
            batch_hashes.append((payload, expected_digest))
            for timestamp in timestamps:
                if timestamp in by_timestamp:
                    raise RuntimeError("duplicate committed recovery key")
                by_timestamp[timestamp] = payload
        count = 0
        first = last = None
        previous = None
        invalid = 0
        digest = hashlib.sha256()
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            with conn.cursor(name=f"recover_verify_{series_number}") as cursor:
                cursor.execute("""
                SELECT timestamp,open,high,low,close,volume,extras,source_key
                FROM quant.candles
                WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
                  AND timestamp >= %s AND timestamp < %s
                ORDER BY timestamp
            """, (*identity, start, end))
                for row in cursor:
                    timestamp = int(row["timestamp"])
                    payload = by_timestamp.pop(timestamp, None)
                    if payload is None:
                        raise RuntimeError("recovery row has no matching committed key")
                    payload.update(_json_bytes({"identity": identity, **row}))
                    if first is None:
                        first = timestamp
                    if previous is not None and timestamp != previous + step:
                        invalid += 1
                    if timestamp % step or row["source_key"] != SOURCE_KEY:
                        invalid += 1
                    extras = dict(row["extras"] or {})
                    if identity[4] == "mark":
                        if extras.get("closed") is not True:
                            invalid += 1
                    elif not _check_trade_extras({**row, "extras": extras}):
                        invalid += 1
                    _valid_values({
                        "open": row["open"], "high": row["high"], "low": row["low"],
                        "close": row["close"], "volume": row["volume"],
                    })
                    digest.update(_json_bytes({
                        "timestamp": timestamp, "open": row["open"], "high": row["high"],
                        "low": row["low"], "close": row["close"], "volume": row["volume"],
                        "extras": extras, "source_key": row["source_key"],
                    }))
                    previous = last = timestamp
                    count += 1
        if by_timestamp or any(payload.hexdigest() != expected for payload, expected in batch_hashes):
            raise RuntimeError(f"committed recovery payload differs from database for {identity}")
        actual_total += count
        metadata = conn.execute("""
            SELECT rows,first_timestamp,last_timestamp FROM quant.candle_datasets
            WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s AND candle_type=%s
        """, identity).fetchone()
        metadata_ok = bool(metadata and (
            int(metadata["rows"]) == count
            and metadata["first_timestamp"] == first
            and metadata["last_timestamp"] == last
        ))
        ok = (
            count == expected_count and first == (start if expected_count else None)
            and last == (end - step if expected_count else None)
            and invalid == 0 and metadata_ok
        )
        if not ok:
            failures.append({"identity": identity, "expected_rows": expected_count,
                             "actual_rows": count, "first_ms": first, "last_ms": last,
                             "invalid_rows_or_gaps": invalid, "metadata_matches": metadata_ok})
        summaries.append({
            "identity": identity,
            "origin_ms": start,
            "end_exclusive_ms": end,
            "expected_rows": expected_count,
            "actual_rows": count,
            "first_ms": first,
            "last_ms": last,
            "invalid_rows_or_gaps": invalid,
            "metadata_matches": metadata_ok,
            "sha256": digest.hexdigest(),
            "ok": ok,
        })
    mirror_summaries = []
    for item in manifest["series"]:
        if item["identity"][4] != "orderflow":
            continue
        target = tuple(item["identity"])
        source = tuple(item["derive_from"])
        step = int(item["interval_ms"])
        start = int(item["origin_ms"])
        end = max(int(cutoff_by_step[step]), start)
        result = conn.execute("""
            SELECT
              count(*) FILTER (WHERE src.timestamp IS NULL) AS source_missing,
              count(*) FILTER (WHERE dst.timestamp IS NULL) AS mirror_missing,
              count(*) FILTER (WHERE src.timestamp IS NOT NULL AND dst.timestamp IS NOT NULL
                AND (src.open IS DISTINCT FROM dst.open OR src.high IS DISTINCT FROM dst.high
                  OR src.low IS DISTINCT FROM dst.low OR src.close IS DISTINCT FROM dst.close
                  OR src.volume IS DISTINCT FROM dst.volume OR src.extras IS DISTINCT FROM dst.extras
                  OR src.source_key IS DISTINCT FROM dst.source_key)) AS different
            FROM (
              SELECT * FROM quant.candles WHERE exchange=%s AND market=%s AND pair=%s
                AND timeframe=%s AND candle_type=%s AND timestamp >= %s AND timestamp < %s
            ) src
            FULL OUTER JOIN (
              SELECT * FROM quant.candles WHERE exchange=%s AND market=%s AND pair=%s
                AND timeframe=%s AND candle_type=%s AND timestamp >= %s AND timestamp < %s
            ) dst ON src.timestamp=dst.timestamp
        """, (*source, start, end, *target, start, end)).fetchone()
        value = {name: int(result[name]) for name in ("source_missing", "mirror_missing", "different")}
        value["identity"] = target
        value["ok"] = not any(value[name] for name in ("source_missing", "mirror_missing", "different"))
        if not value["ok"]:
            failures.append(value)
        mirror_summaries.append(value)

    identities = [tuple(row["identity"]) for row in manifest["series"]]
    target_sql, target_params = _target_predicate(identities)
    metadata_count = conn.execute(
        f"SELECT count(*) AS count FROM quant.candle_datasets WHERE {target_sql}", target_params
    ).fetchone()["count"]
    source_count = conn.execute(
        "SELECT count(*) AS count FROM quant.candles WHERE source_key=%s", (SOURCE_KEY,)
    ).fetchone()["count"]
    baseline = _verified_baseline()
    base_current = _base_baseline(conn, exclude_recovery=True, identities=identities)
    base_unchanged = all(base_current[name] == baseline[name] for name in (
        "candle_rows", "candle_sha256", "dataset_rows", "dataset_sha256",
    ))
    if not base_unchanged or metadata_count != len(identities):
        failures.append({"base_unchanged": base_unchanged,
                         "target_dataset_count": metadata_count,
                         "expected_target_dataset_count": len(identities)})
    if int(source_count) != actual_total:
        failures.append({"source_rows": int(source_count), "verified_rows": actual_total})
    return {
        "version": 1,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "binance_usdm_public_rest",
        "read_only": True,
        "cluster_system_identifier": SYSTEM_ID,
        "target_bind": f"{HOST}:{PORT}",
        "series_count": len(summaries),
        "expected_rows": expected_total,
        "actual_rows": actual_total,
        "target_dataset_count": metadata_count,
        "source_rows": int(source_count),
        "base_snapshot_unchanged": base_unchanged,
        "missing_rows": expected_total - actual_total,
        "failure_count": len(failures),
        "ok": not failures and len(summaries) == 126,
        "failures": failures,
        "orderflow_mirrors": mirror_summaries,
        "series": summaries,
    }


def open_journal(*, resume: bool, manifest: dict[str, Any]) -> RollbackJournal:
    if resume:
        # 续传只接受上次已登记的完整日志，无校验记录的中断批次须独立核对。
        if not JOURNAL_PATH.is_file() or not CHECKSUM_PATH.is_file():
            raise RuntimeError("resume requires a recorded rollback journal and checksums")
        recorded = _recorded_checksums()
        if any((EVIDENCE / name).exists() or name in recorded
               for name in ("rollback_intent.json", "rollback_result.json")):
            raise RuntimeError("rolled-back recovery cannot be resumed")
        validated_hash = _validate_rollback_journal(manifest)
        _committed_batches(manifest, validated_hash.hexdigest())
        return RollbackJournal(JOURNAL_PATH, validated_hash=validated_hash)
    if JOURNAL_PATH.exists() or CHECKSUM_PATH.exists():
        raise RuntimeError("recovery evidence already exists; use --resume for an existing recovery")
    journal = RollbackJournal(JOURNAL_PATH)
    journal.write({"type": "metadata", "version": 1,
                   "cluster_system_identifier": SYSTEM_ID,
                   "source_key": SOURCE_KEY,
                   "rollback": "delete only listed keys with matching recovery source_key"},
                  durable=True)
    return journal


def _validate_rollback_journal(manifest: dict[str, Any]):
    """Return the validated hash state so only our own appends extend the trusted log."""
    journal_digest = _recorded_checksums().get(JOURNAL_PATH.name)
    if not journal_digest:
        raise RuntimeError("rollback journal does not match its latest recorded checksum")
    allowed = {tuple(item["identity"]): item for item in manifest["series"]}
    current_time_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    journal_hash = hashlib.sha256()
    with JOURNAL_PATH.open("rb") as handle:
        for line_number, raw_line in enumerate(handle, 1):
            journal_hash.update(raw_line)
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"rollback journal is invalid at line {line_number}") from exc
            if not isinstance(record, dict) or not raw_line.endswith(b"\n"):
                raise RuntimeError(f"rollback journal is invalid at line {line_number}")
            if record.get("type") != "inserted":
                continue
            if not isinstance(record.get("identity"), list):
                raise RuntimeError(f"rollback journal key is invalid at line {line_number}")
            identity = tuple(record["identity"])
            if len(identity) != len(RECOVERY_IDENTITIES) or not all(
                isinstance(value, str) for value in identity
            ):
                raise RuntimeError(f"rollback journal key is invalid at line {line_number}")
            item = allowed.get(identity)
            try:
                timestamp = int(record["timestamp"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(f"rollback journal key is invalid at line {line_number}") from exc
            if (
                item is None
                or record.get("source_key") != SOURCE_KEY
                or timestamp < int(item["origin_ms"])
                or timestamp % int(item["interval_ms"])
                or timestamp >= current_time_ms
            ):
                raise RuntimeError(f"rollback journal key exceeds the approved scope at line {line_number}")
    if not JOURNAL_PATH.stat().st_size or journal_hash.hexdigest() != journal_digest:
        raise RuntimeError("rollback journal does not match its latest recorded checksum")
    return journal_hash


def rollback_recovery(conn, manifest: dict[str, Any]) -> dict[str, Any]:
    """Delete only journaled recovery rows, then prove the base snapshot hash returned."""
    if not BASELINE_PATH.exists() or not BASELINE_DUMP.exists() or not JOURNAL_PATH.exists():
        raise RuntimeError("rollback requires the recorded pre-recovery dump, baseline and journal")
    verified_journal = _validate_rollback_journal(manifest).hexdigest()
    saved = _verified_baseline()
    with conn.transaction():
        conn.execute("""
            CREATE TEMP TABLE rollback_raw (
              exchange text,market text,pair text,timeframe text,candle_type text,
              timestamp bigint,source_key text
            ) ON COMMIT DROP
        """)
        # 校验真正装入临时表的字节，防止两次读取之间日志被替换。
        loaded_hash = hashlib.sha256()
        with conn.cursor().copy("COPY rollback_raw FROM STDIN") as copy:
            with JOURNAL_PATH.open("rb") as handle:
                for line in handle:
                    loaded_hash.update(line)
                    record = json.loads(line)
                    if record.get("type") != "inserted":
                        continue
                    identity = record["identity"]
                    copy.write_row((*identity, int(record["timestamp"]), record["source_key"]))
        if loaded_hash.hexdigest() != verified_journal:
            raise RuntimeError("rollback journal changed while loading keys")
        conn.execute("""
            CREATE TEMP TABLE rollback_keys ON COMMIT DROP AS
            SELECT DISTINCT * FROM rollback_raw
        """)
        # 写入意图在事务提交前落盘，已缺失的键可以跳过，现存行必须匹配来源。
        preflight = conn.execute("""
            SELECT count(*) FILTER (WHERE c.timestamp IS NULL) AS missing_count,
                   count(*) FILTER (WHERE k.source_key IS DISTINCT FROM %s OR
                     (c.timestamp IS NOT NULL AND c.source_key IS DISTINCT FROM k.source_key)
                   ) AS mismatch_count
            FROM rollback_keys k
            LEFT JOIN quant.candles c USING (exchange,market,pair,timeframe,candle_type,timestamp)
        """, (SOURCE_KEY,)).fetchone()
        unjournaled = conn.execute("""
            SELECT count(*) AS count FROM quant.candles c
            WHERE c.source_key=%s AND NOT EXISTS (
              SELECT 1 FROM rollback_keys k
              WHERE (k.exchange,k.market,k.pair,k.timeframe,k.candle_type,k.timestamp) =
                    (c.exchange,c.market,c.pair,c.timeframe,c.candle_type,c.timestamp)
            )
        """, (SOURCE_KEY,)).fetchone()["count"]
        if preflight["mismatch_count"] or unjournaled:
            raise RuntimeError("rollback preflight found changed or unjournaled recovery rows")
        removed = conn.execute("""
            DELETE FROM quant.candles c USING rollback_keys k
            WHERE (c.exchange,c.market,c.pair,c.timeframe,c.candle_type,c.timestamp) =
                  (k.exchange,k.market,k.pair,k.timeframe,k.candle_type,k.timestamp)
              AND c.source_key=k.source_key
        """).rowcount
        conn.execute("""
            DELETE FROM quant.candle_datasets d
            WHERE EXISTS (
                SELECT 1 FROM rollback_keys k
                WHERE (k.exchange,k.market,k.pair,k.timeframe,k.candle_type) =
                      (d.exchange,d.market,d.pair,d.timeframe,d.candle_type)
            ) AND NOT EXISTS (
                SELECT 1 FROM quant.candles c WHERE c.exchange=d.exchange
                  AND c.market=d.market AND c.pair=d.pair AND c.timeframe=d.timeframe
                  AND c.candle_type=d.candle_type
            )
        """)
        after = _base_baseline(conn)
        if any(after[name] != saved[name] for name in (
            "candle_rows", "candle_sha256", "dataset_rows", "dataset_sha256",
        )):
            raise RuntimeError("rollback completed but base database hash did not return to baseline")
        # 事务提交前持久化意图。即使随后的报告写入失败，也只能重试回滚，不能续写旧日志。
        _atomic_json(EVIDENCE / "rollback_intent.json", {
            "journal_sha256": verified_journal, "cluster_system_identifier": SYSTEM_ID,
            "database": DATABASE,
        })
    return {
        "status": "rolled_back",
        "journal_sha256": verified_journal,
        "removed_rows": removed,
        "already_missing_rows": preflight["missing_count"],
        "base_snapshot_restored": True,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    }


class _CanaryRollback(Exception):
    pass


async def run_canary(conn, journal: RollbackJournal, manifest: dict[str, Any]) -> dict[str, Any]:
    """Exercise one real insert in a transaction that is intentionally rolled back."""
    ensure_recovery_baseline(conn, manifest)
    canary_baseline = _base_baseline(conn)
    identity = ("binance", "futures", "AAVE/USDT:USDT", "1m", "futures")
    item = next(row for row in manifest["series"] if tuple(row["identity"]) == identity)
    async with AiohttpPublicTransport(timeout_seconds=15, retries=0) as transport:
        source = BinanceUsdMSource(transport)
        now = await source.server_time()
        start = int(item["origin_ms"])
        step = int(item["interval_ms"])
        candle_rows = await source.candles(
            item["symbol"], "1m", limit=1, now_ms=now,
            start_time_ms=start, end_time_ms=start + step - 1,
        )
        await source.aclose()
    if len(candle_rows) != 1:
        raise RuntimeError("canary source did not return its pinned historical first candle")
    row = candle_row(identity, candle_rows[0])
    try:
        with conn.transaction():
            inserted = _insert_rows(conn, journal, [row], batch_id="transactional-canary")
            stored = conn.execute("""
                SELECT timestamp,open,high,low,close,volume,extras,source_key
                FROM quant.candles WHERE exchange=%s AND market=%s AND pair=%s
                  AND timeframe=%s AND candle_type=%s AND timestamp=%s
            """, (*identity, row["timestamp"])).fetchone()
            if inserted != 1 or stored is None or not _same_payload(dict(stored), row):
                raise RuntimeError("canary insert did not round-trip exactly")
            raise _CanaryRollback()
    except _CanaryRollback:
        pass
    remaining = conn.execute("""
        SELECT count(*) AS count FROM quant.candles
        WHERE exchange=%s AND market=%s AND pair=%s AND timeframe=%s
          AND candle_type=%s AND timestamp=%s
    """, (*identity, row["timestamp"])).fetchone()["count"]
    if remaining:
        raise RuntimeError("canary rollback left a candle in the recovery database")
    current = _base_baseline(conn)
    if any(current[name] != canary_baseline[name] for name in (
        "candle_rows", "candle_sha256", "dataset_rows", "dataset_sha256",
    )):
        raise RuntimeError("canary rollback changed the pre-canary database snapshot")
    journal.write({"type": "canary_rolled_back", "identity": identity,
                   "timestamp": row["timestamp"]}, durable=True)
    return {
        "status": "canary_passed_and_rolled_back",
        "identity": identity,
        "timestamp": row["timestamp"],
        "source": "binance_usdm_public_rest",
        "database_write_tested": True,
        "transaction_rolled_back": True,
        "base_snapshot_unchanged": True,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _verify_cycle(conn, manifest: dict[str, Any], result: dict[str, Any],
                  journal: RollbackJournal) -> dict[str, Any]:
    cutoffs = {
        int(step): int(cutoff)
        for step, cutoff in result["cutoff_by_interval_ms"].items()
    }
    verification = verify_recovery(conn, manifest, cutoffs, journal.digest)
    journal.check_integrity()
    _atomic_json(EVIDENCE / "verification.json", verification)
    result["verification"] = {
        key: verification[key] for key in (
            "ok", "expected_rows", "actual_rows", "missing_rows",
            "target_dataset_count", "base_snapshot_unchanged", "failure_count",
        )
    }
    result["status"] = "complete" if verification["ok"] else "verification_failed"
    return verification


def _write_watch_error(cycle: int, error: str, journal: RollbackJournal) -> None:
    journal.check_integrity()
    status = {
        "cycle": cycle,
        "state": "error",
        "source": "binance_usdm_public_rest",
        "last_error": error,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_json(STATUS_PATH, status)
    write_recovery_checksums(verified_journal=journal.digest)
    print(json.dumps(status, ensure_ascii=False), flush=True)


def _ensure_evidence_volume_mounted() -> None:
    if not SYSTEM_ID:
        raise RuntimeError("local recovery target is not configured")
    result = subprocess.run(
        ["/sbin/mount"], check=True, capture_output=True, text=True,
    )
    expected_mount = f" on {RECOVERY_ROOT.parent} ("
    if not any(line.startswith("/dev/") and expected_mount in line
               for line in result.stdout.splitlines()):
        raise RuntimeError("recovery evidence volume is not mounted at its expected path")


def _next_cycle_number() -> int:
    if not STATUS_PATH.exists():
        return 1
    try:
        previous = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        return int(previous.get("cycle", 0)) + 1
    except (OSError, ValueError, TypeError):
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--apply", action="store_true", help="recover all pinned series once")
    actions.add_argument("--watch", action="store_true", help="continuously ingest closed bars")
    actions.add_argument("--verify", action="store_true", help="verify a completed cutoff")
    actions.add_argument("--rollback", action="store_true", help="delete journaled recovery rows")
    actions.add_argument("--canary", action="store_true", help="test and roll back one real insert")
    parser.add_argument("--resume", action="store_true", help="resume an existing recovery journal")
    parser.add_argument("--interval-seconds", type=int, default=300)
    parser.add_argument("--cutoff-ms", type=int, help="verification end time, exclusive and aligned")
    args = parser.parse_args(argv)
    if args.interval_seconds < 30:
        parser.error("--interval-seconds must be at least 30")
    if (args.verify or args.rollback) and args.resume:
        parser.error("--resume applies only to writes")
    if args.watch and not args.resume:
        parser.error("--watch requires --resume after the initial recovery journal exists")
    if not SYSTEM_ID:
        parser.error("missing isolated recovery settings in database/runtime")
    lock = None
    conn = None
    journal = None
    try:
        _ensure_evidence_volume_mounted()
        lock = _acquire_lock()
        manifest = load_or_create_manifest()
        if args.watch:
            while True:
                cycle_started = time.monotonic()
                cycle = _next_cycle_number()
                cycle_conn = None
                _ensure_evidence_volume_mounted()
                cycle_journal = open_journal(resume=True, manifest=manifest)
                try:
                    cycle_conn = connect_recovery()
                    ensure_recovery_baseline(cycle_conn, manifest)
                    result = asyncio.run(run_cycle(
                        conn=cycle_conn, journal=cycle_journal, manifest=manifest,
                        make_baseline=True, cycle_number=cycle,
                    ))
                    verification = _verify_cycle(cycle_conn, manifest, result, cycle_journal)
                    _atomic_json(REPORT_PATH, result)
                    state = "healthy" if verification["ok"] else "error"
                    _atomic_json(STATUS_PATH, {
                        **result, "state": state,
                        "last_error": None if verification["ok"] else "verification_failed",
                    })
                    write_recovery_checksums(verified_journal=cycle_journal.digest)
                    print(json.dumps({key: value for key, value in result.items()
                                      if key not in ("series",)}, ensure_ascii=False), flush=True)
                except Exception as exc:
                    try:
                        _write_watch_error(cycle, type(exc).__name__, cycle_journal)
                    except OSError:
                        print(json.dumps({"cycle": cycle, "state": "error",
                                          "last_error": type(exc).__name__}), flush=True)
                finally:
                    try:
                        cycle_journal.close()
                    except OSError as exc:
                        _write_watch_error(cycle, f"journal_close:{type(exc).__name__}", cycle_journal)
                    if cycle_conn is not None:
                        try:
                            cycle_conn.close()
                        except Exception as exc:
                            _write_watch_error(cycle, f"database_close:{type(exc).__name__}", cycle_journal)
                remaining = args.interval_seconds - (time.monotonic() - cycle_started)
                if remaining > 0:
                    time.sleep(remaining)
        conn = connect_recovery()
        if args.verify:
            if not BASELINE_PATH.exists():
                raise RuntimeError("recovery baseline does not exist")
            if args.cutoff_ms is not None:
                cutoff_by_step = {}
                for item in manifest["series"]:
                    step = int(item["interval_ms"])
                    if args.cutoff_ms % step:
                        raise ValueError("verification cutoff is not aligned to every interval")
                    cutoff_by_step[step] = args.cutoff_ms
            else:
                report = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
                cutoff_by_step = {int(key): int(value) for key, value in
                                  report["cutoff_by_interval_ms"].items()}
            verified_journal = _validate_rollback_journal(manifest).hexdigest()
            result = verify_recovery(conn, manifest, cutoff_by_step, verified_journal)
            if _sha256(JOURNAL_PATH) != verified_journal:
                raise RuntimeError("rollback journal changed during verification")
            _atomic_json(EVIDENCE / "verification.json", result)
            write_recovery_checksums(verified_journal=verified_journal)
            print(json.dumps({key: value for key, value in result.items() if key != "series"},
                             ensure_ascii=False, allow_nan=False))
            return 0 if result["ok"] else 1
        if args.rollback:
            result = rollback_recovery(conn, manifest)
            _atomic_json(EVIDENCE / "rollback_result.json", result)
            write_recovery_checksums(verified_journal=result["journal_sha256"])
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.apply or args.canary:
            ensure_recovery_baseline(conn, manifest)
        journal = open_journal(resume=args.resume, manifest=manifest)
        if args.canary:
            result = asyncio.run(run_canary(conn, journal, manifest))
            journal.check_integrity()
            _atomic_json(EVIDENCE / "recovery_canary.json", result)
            write_recovery_checksums(verified_journal=journal.digest)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        cycle = _next_cycle_number()
        result = asyncio.run(run_cycle(
            conn=conn, journal=journal, manifest=manifest,
            make_baseline=True, cycle_number=cycle,
        ))
        _atomic_json(REPORT_PATH, result)
        verification = _verify_cycle(conn, manifest, result, journal)
        _atomic_json(REPORT_PATH, result)
        _atomic_json(STATUS_PATH, {**result, "state": result["status"], "last_error": None})
        write_recovery_checksums(verified_journal=journal.digest)
        print(json.dumps({key: value for key, value in result.items()
                          if key not in ("series",)}, ensure_ascii=False))
        return 0 if verification["ok"] else 1
    except (OSError, ValueError, RuntimeError, PublicDataUnavailable,
            subprocess.SubprocessError, psycopg.Error) as exc:
        result = {
            "status": "error",
            "error": type(exc).__name__,
            "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": "binance_usdm_public_rest",
        }
        if lock is not None and journal is not None:
            try:
                _ensure_evidence_volume_mounted()
                journal.check_integrity()
                _atomic_json(STATUS_PATH, result)
                write_recovery_checksums(verified_journal=journal.digest)
            except (OSError, RuntimeError):
                pass
        print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        if journal is not None:
            journal.close()
        if conn is not None:
            conn.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
