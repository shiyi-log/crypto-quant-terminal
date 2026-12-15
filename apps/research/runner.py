"""Run the frozen strategy acceptance protocol on an explicit market archive.

The runner intentionally accepts only an archive supplied by the caller.  It
does not download data, create placeholder rows, or infer missing fees and
funding.  A report with ``insufficient_evidence`` is the expected result when
an archive is incomplete.

Accepted row fields (JSON, JSONL, and CSV)

* ``timestamp_ms`` or an ISO ``timestamp``
* ``gross_return`` as a daily fractional return
* ``fee_return`` (or ``fees``), ``funding_return`` (or ``funding``), and
  ``slippage_return`` (or ``slippage``), all as fractions of equity
* ``initial_equity`` and ``equity`` at the start and end of the observation
* ``equity_path`` with 97 ordered objects containing ``timestamp_ms`` and
  ``equity`` for every 15 minute mark from UTC day start through day end
* optional ``max_position_fraction`` for concentration evidence

The fee, funding, and slippage fields are required.  A missing cost field is
never silently treated as zero.

Promotion also requires a frozen strategy manifest, a candidate manifest
registered before the forward window, and a trade level cost manifest. The
cost manifest contains ``fills`` and ``funding`` arrays and is reconciled to
each daily archive cost before its hash is accepted as evidence.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from packages.research_protocol import (
    AcceptanceResult,
    Decision,
    INTRADAY_OBSERVATIONS_PER_DAY,
    StrategyIdentity,
    evaluate_acceptance,
    split_three_year_window,
)


class ArchiveFormatError(ValueError):
    """The archive is missing required, auditable fields."""


def _number(value: Any, field: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool) or value is None or isinstance(value, str) and not value.strip():
        raise ArchiveFormatError(f"{field} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ArchiveFormatError(f"{field} must be a finite number") from exc
    if not math.isfinite(result) or (not allow_negative and result < 0):
        raise ArchiveFormatError(f"{field} must be a finite number")
    return result


def _timestamp_ms(row: Mapping[str, Any]) -> int:
    raw = row.get("timestamp_ms", row.get("ts_ms"))
    if raw is None:
        raw = row.get("timestamp")
    if raw is None:
        raise ArchiveFormatError("timestamp_ms or timestamp is required")
    if isinstance(raw, str) and not raw.strip().lstrip("-").isdigit():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ArchiveFormatError(f"invalid timestamp: {raw!r}") from exc
        if parsed.tzinfo is None:
            raise ArchiveFormatError("timestamp must include a timezone")
        result = int(parsed.astimezone(UTC).timestamp() * 1000)
    else:
        result = int(_number(raw, "timestamp_ms"))
    if result <= 0:
        raise ArchiveFormatError("timestamp_ms must be positive")
    return result


def _field(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return None


def _equity_path(value: Any) -> tuple[tuple[float, ...] | None, tuple[int, ...] | None]:
    if value is None:
        return None, None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ArchiveFormatError("equity_path must be a JSON array") from exc
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ArchiveFormatError("equity_path must be an array of ordered positive equity values")
    if value and all(isinstance(item, Mapping) for item in value):
        try:
            raw_timestamps = tuple(item["timestamp_ms"] for item in value)
            values = tuple(_number(item["equity"], "equity_path", allow_negative=False) for item in value)
        except (KeyError, TypeError, ValueError) as exc:
            raise ArchiveFormatError("equity_path objects require timestamp_ms and equity") from exc
        if any(isinstance(item, bool) or not isinstance(item, int) for item in raw_timestamps):
            raise ArchiveFormatError("equity_path timestamps must be integers")
        timestamps = raw_timestamps
        if any(later <= earlier for earlier, later in zip(timestamps, timestamps[1:])):
            raise ArchiveFormatError("equity_path timestamps must increase strictly")
    elif value and not any(isinstance(item, Mapping) for item in value):
        values = tuple(_number(item, "equity_path", allow_negative=False) for item in value)
        timestamps = None
    else:
        return None, None
    if len(values) < 2 or any(item <= 0 for item in values):
        raise ArchiveFormatError("equity_path must contain at least opening and closing equity")
    return values, timestamps


@dataclass(frozen=True, slots=True)
class ArchiveRecord:
    timestamp_ms: int
    gross_return: float
    fee_return: float
    funding_return: float
    slippage_return: float
    equity: float
    initial_equity: float | None = None
    equity_path: tuple[float, ...] | None = None
    equity_path_timestamps_ms: tuple[int, ...] | None = None
    max_position_fraction: float | None = None

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "ArchiveRecord":
        required = {
            "gross_return": _field(row, "gross_return", "gross", "return"),
            "fee_return": _field(row, "fee_return", "fees", "fee"),
            "funding_return": _field(row, "funding_return", "funding"),
            "slippage_return": _field(row, "slippage_return", "slippage"),
            "equity": _field(row, "equity", "equity_usdt", "account_equity"),
            "initial_equity": _field(row, "initial_equity", "start_equity"),
        }
        missing = [key for key, value in required.items() if value is None and key != "initial_equity"]
        if missing:
            raise ArchiveFormatError(f"missing required field(s): {', '.join(missing)}")
        concentration = _field(row, "max_position_fraction", "concentration_fraction")
        equity_path, equity_path_timestamps_ms = _equity_path(_field(row, "equity_path", "intraday_equity"))
        return cls(
            timestamp_ms=_timestamp_ms(row),
            gross_return=_number(required["gross_return"], "gross_return"),
            fee_return=_number(required["fee_return"], "fee_return", allow_negative=False),
            funding_return=_number(required["funding_return"], "funding_return"),
            slippage_return=_number(required["slippage_return"], "slippage_return", allow_negative=False),
            equity=_number(required["equity"], "equity", allow_negative=False),
            initial_equity=(
                None
                if required["initial_equity"] is None
                else _number(required["initial_equity"], "initial_equity", allow_negative=False)
            ),
            equity_path=equity_path,
            equity_path_timestamps_ms=equity_path_timestamps_ms,
            max_position_fraction=(
                None
                if concentration is None
                else _number(concentration, "max_position_fraction", allow_negative=False)
            ),
        )


def _read_file(path: Path) -> list[Mapping[str, Any]]:
    suffix = path.suffix.lower()
    try:
        if suffix == ".csv":
            with path.open(newline="", encoding="utf-8") as handle:
                return list(csv.DictReader(handle))
        if suffix == ".jsonl":
            rows: list[Mapping[str, Any]] = []
            with path.open(encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ArchiveFormatError(f"{path}:{line_number}: invalid JSON") from exc
                    if not isinstance(value, Mapping):
                        raise ArchiveFormatError(f"{path}:{line_number}: row must be an object")
                    rows.append(value)
            return rows
        if suffix == ".json":
            with path.open(encoding="utf-8") as handle:
                value = json.load(handle)
            if isinstance(value, Mapping):
                for key in ("records", "rows", "data", "observations"):
                    if key in value:
                        value = value[key]
                        break
            if not isinstance(value, list) or not all(isinstance(row, Mapping) for row in value):
                raise ArchiveFormatError(f"{path}: expected an array of row objects")
            return value
    except OSError as exc:
        raise ArchiveFormatError(f"cannot read archive {path}: {exc}") from exc
    raise ArchiveFormatError(f"unsupported archive format: {path.name} (use .csv, .jsonl, or .json)")


def load_archive(path: str | Path) -> tuple[ArchiveRecord, ...]:
    """Load and validate one archive file or a directory of archive files."""
    selected = Path(path)
    if not selected.exists():
        raise ArchiveFormatError(f"archive path does not exist: {selected}")
    files = [selected] if selected.is_file() else sorted(
        item for item in selected.rglob("*") if item.suffix.lower() in {".csv", ".jsonl", ".json"}
    )
    if not files:
        raise ArchiveFormatError(f"archive path contains no CSV, JSONL, or JSON files: {selected}")
    records: list[ArchiveRecord] = []
    for file_path in files:
        records.extend(ArchiveRecord.from_mapping(row) for row in _read_file(file_path))
    if not records:
        raise ArchiveFormatError("archive contains no observations")
    records.sort(key=lambda record: record.timestamp_ms)
    timestamps = [record.timestamp_ms for record in records]
    if len(set(timestamps)) != len(timestamps):
        raise ArchiveFormatError("archive contains duplicate timestamps")
    if any(record.equity <= 0 for record in records):
        raise ArchiveFormatError("equity must be positive")
    return tuple(records)


def _daily_starts(records: Sequence[ArchiveRecord]) -> tuple[int, ...]:
    return tuple(record.timestamp_ms for record in records)


def _stress_passed(
    records: Sequence[ArchiveRecord],
    *,
    funding: bool,
    drawdown_limit: float,
) -> bool:
    """Apply a conservative 50% adverse cost stress and check viability.

    The archive's 15 minute path is retained when checking drawdown.  A
    daily close to close series can hide an intraday breach of the risk
    limit, so the stress scenario changes each day's endpoint while keeping
    the observed path shape between its opening and closing equity.
    """
    gross = [record.gross_return for record in records]
    fees = [record.fee_return * 1.5 for record in records]
    slippage = [record.slippage_return * 1.5 for record in records]
    if funding:
        funding_values = [max(0.0, record.funding_return) * 1.5 for record in records]
    else:
        funding_values = [record.funding_return for record in records]
    net = [g - fee - slip - fund for g, fee, slip, fund in zip(gross, fees, slippage, funding_values)]
    if any(value <= -1 or not math.isfinite(value) for value in net):
        return False
    stressed_path: list[float] = []
    stressed_start = records[0].initial_equity
    if stressed_start is None or stressed_start <= 0:
        return False
    for value in net:
        if value <= -1 or not math.isfinite(value):
            return False
    for record, value in zip(records, net):
        actual_start = record.initial_equity
        actual_end = record.equity
        path = record.equity_path
        if (
            actual_start is None
            or actual_start <= 0
            or actual_end <= 0
            or path is None
            or len(path) < 2
            or any(not math.isfinite(point) or point <= 0 for point in path)
        ):
            return False
        stressed_end = stressed_start * (1 + value)
        actual_delta = actual_end - actual_start
        stressed_delta = stressed_end - stressed_start
        if abs(actual_delta) > 1e-12:
            scale = stressed_delta / actual_delta
            day_path = [stressed_start + (point - actual_start) * scale for point in path]
        else:
            # A flat observed day still needs the stressed endpoint.  Add the
            # adverse drift linearly while retaining any intraday excursions.
            denominator = len(path) - 1
            day_path = [
                stressed_start
                + (point - actual_start)
                + stressed_delta * index / denominator
                for index, point in enumerate(path)
            ]
        if any(not math.isfinite(point) or point <= 0 for point in day_path):
            return False
        if stressed_path and not math.isclose(stressed_path[-1], day_path[0], rel_tol=1e-9, abs_tol=1e-8):
            return False
        stressed_path.extend(day_path if not stressed_path else day_path[1:])
        stressed_start = stressed_end
    if not stressed_path:
        return False
    annualized = math.prod(1 + value for value in net) ** (365 / len(net)) - 1
    peak = stressed_path[0]
    drawdown = 0.0
    for point in stressed_path:
        peak = max(peak, point)
        drawdown = max(drawdown, 1 - point / peak)
    return annualized >= 0 and drawdown <= drawdown_limit


def _result_dict(result: AcceptanceResult) -> dict[str, Any]:
    return {
        "decision": result.decision.value,
        "net_return": result.net_return,
        "annualized_return": result.annualized_return,
        "lower_bound": result.lower_bound,
        "maximum_drawdown": result.maximum_drawdown,
        "reasons": list(result.reasons),
        "observations": result.observations,
    }


def _archive_digest(path: Path) -> str | None:
    """Hash the exact archive files so the emitted evidence has a stable identity."""
    if not path.exists():
        return None
    digest = hashlib.sha256()
    files = [path] if path.is_file() else sorted(item for item in path.rglob("*") if item.is_file())
    for file_path in files:
        relative = file_path.name if path.is_file() else str(file_path.relative_to(path))
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _read_manifest(path: str | Path | None) -> tuple[dict[str, Any] | None, str | None]:
    if path is None:
        return None, None
    selected = Path(path)
    if not selected.is_file():
        return None, None
    try:
        raw = selected.read_bytes()
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None, None
    if not isinstance(payload, dict) or not raw.strip():
        return None, None
    return payload, hashlib.sha256(raw).hexdigest()


def _verify_candidate_manifest(
    path: str | Path | None,
    *,
    strategy_identity: StrategyIdentity | None,
    t0_ms: int | None,
    candidate_count: int | None,
) -> tuple[str | None, int | None]:
    payload, digest = _read_manifest(path)
    if payload is None or strategy_identity is None or t0_ms is None or candidate_count is None:
        return None, None
    candidate_ids = payload.get("candidate_ids")
    registered_at_ms = payload.get("registered_at_ms")
    if (
        payload.get("strategy_identity_hash") != strategy_identity.identity_hash
        or payload.get("t0_ms") != t0_ms
        or not isinstance(registered_at_ms, int)
        or isinstance(registered_at_ms, bool)
        or not isinstance(candidate_ids, list)
        or len(candidate_ids) != candidate_count
        or not all(isinstance(item, str) and item for item in candidate_ids)
        or len(set(candidate_ids)) != len(candidate_ids)
    ):
        return None, None
    start_ms = split_three_year_window(t0_ms).forward_start_ms
    if registered_at_ms >= start_ms or strategy_identity.created_at_ms >= start_ms:
        return None, None
    return digest, registered_at_ms


def _load_strategy_identity(path: str | Path | None) -> StrategyIdentity | None:
    payload, _ = _read_manifest(path)
    if payload is None:
        return None
    required = ("strategy_id", "version", "universe", "features", "portfolio", "costs", "risk", "data_manifest", "created_at_ms")
    if any(key not in payload for key in required):
        return None
    if any(not isinstance(payload[key], Mapping) for key in ("universe", "features", "portfolio", "costs", "risk", "data_manifest")):
        return None
    try:
        identity = StrategyIdentity.freeze(
            strategy_id=payload["strategy_id"],
            version=payload["version"],
            universe=payload["universe"],
            features=payload["features"],
            portfolio=payload["portfolio"],
            costs=payload["costs"],
            risk=payload["risk"],
            data_manifest=payload["data_manifest"],
            created_at_ms=payload["created_at_ms"],
        )
    except (TypeError, ValueError):
        return None
    declared_hash = payload.get("identity_hash")
    if declared_hash is not None and declared_hash != identity.identity_hash:
        return None
    return identity


def _verify_cost_manifest(
    path: str | Path | None,
    *,
    archive_sha256: str | None,
    records: Sequence[ArchiveRecord],
) -> str | None:
    """Reconcile the archive's daily cost totals to a hashed fill/funding ledger."""
    payload, digest = _read_manifest(path)
    if payload is None or not archive_sha256 or payload.get("archive_sha256") != archive_sha256:
        return None
    fills = payload.get("fills")
    funding = payload.get("funding")
    if not isinstance(fills, list) or not isinstance(funding, list):
        return None
    daily: dict[int, dict[str, float]] = {}
    fill_ids: set[tuple[str, str]] = set()
    funding_ids: set[str] = set()
    try:
        for row in fills:
            if not isinstance(row, Mapping):
                return None
            trade_id = str(row["trade_id"])
            symbol = str(row["symbol"])
            if not trade_id or not symbol or (symbol, trade_id) in fill_ids:
                return None
            fill_ids.add((symbol, trade_id))
            raw_timestamp_ms = row["timestamp_ms"]
            if isinstance(raw_timestamp_ms, bool) or not isinstance(raw_timestamp_ms, int):
                return None
            timestamp_ms = raw_timestamp_ms
            side = str(row["side"]).upper()
            if side not in {"BUY", "SELL"} or str(row["commission_asset"]).upper() != "USDT":
                return None
            quantity = _number(row["quantity"], "quantity", allow_negative=False)
            expected = _number(row["expected_price"], "expected_price", allow_negative=False)
            actual = _number(row["actual_price"], "actual_price", allow_negative=False)
            commission = _number(row["commission_usdt"], "commission_usdt", allow_negative=False)
            if quantity <= 0 or expected <= 0 or actual <= 0:
                return None
            adverse = max(0.0, (actual - expected) * quantity * (1 if side == "BUY" else -1))
            item = daily.setdefault(timestamp_ms // 86_400_000, {"fee": 0.0, "slippage": 0.0, "funding": 0.0})
            item["fee"] += commission
            item["slippage"] += adverse
        for row in funding:
            if not isinstance(row, Mapping):
                return None
            transaction_id = str(row["transaction_id"])
            if not transaction_id or transaction_id in funding_ids:
                return None
            funding_ids.add(transaction_id)
            raw_timestamp_ms = row["timestamp_ms"]
            if isinstance(raw_timestamp_ms, bool) or not isinstance(raw_timestamp_ms, int):
                return None
            timestamp_ms = raw_timestamp_ms
            if str(row["asset"]).upper() != "USDT":
                return None
            income = _number(row["income_usdt"], "income_usdt")
            item = daily.setdefault(timestamp_ms // 86_400_000, {"fee": 0.0, "slippage": 0.0, "funding": 0.0})
            item["funding"] -= income
        for record in records:
            if record.initial_equity is None or record.initial_equity <= 0:
                return None
            values = daily.get(record.timestamp_ms // 86_400_000, {"fee": 0.0, "slippage": 0.0, "funding": 0.0})
            expected = {
                "fee_return": values["fee"] / record.initial_equity,
                "slippage_return": values["slippage"] / record.initial_equity,
                "funding_return": values["funding"] / record.initial_equity,
            }
            for name, value in expected.items():
                if not math.isclose(getattr(record, name), value, rel_tol=1e-6, abs_tol=1e-8):
                    return None
        record_days = {record.timestamp_ms // 86_400_000 for record in records}
        if set(daily) - record_days:
            return None
    except (KeyError, TypeError, ValueError, ArchiveFormatError):
        return None
    return digest


@dataclass(frozen=True, slots=True)
class ResearchReport:
    generated_at_ms: int
    archive_path: str
    archive_sha256: str | None
    t0_ms: int | None
    development: dict[str, Any]
    forward: dict[str, Any]
    decision: str
    reasons: tuple[str, ...]
    evidence: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class ResearchRunner:
    """Run the frozen three-year protocol on validated records."""

    def __init__(
        self,
        records: Sequence[ArchiveRecord],
        *,
        archive_path: str = "<memory>",
        candidate_count: int | None = None,
        strategy_identity: StrategyIdentity | None = None,
        candidate_evidence_path: str | None = None,
        cost_evidence_path: str | None = None,
        seed: int = 0,
        n_resamples: int = 20_000,
    ) -> None:
        if not records:
            raise ArchiveFormatError("at least one archive record is required")
        if candidate_count is not None and (
            isinstance(candidate_count, bool) or not isinstance(candidate_count, int) or candidate_count < 1
        ):
            raise ValueError("candidate_count must be a positive integer")
        if n_resamples < 1:
            raise ValueError("n_resamples must be positive")
        self.records = tuple(sorted(records, key=lambda record: record.timestamp_ms))
        self.archive_path = archive_path
        self.candidate_count = candidate_count
        self.strategy_identity = strategy_identity
        self.candidate_evidence_path = candidate_evidence_path
        self.cost_evidence_path = cost_evidence_path
        self.seed = seed
        self.n_resamples = n_resamples

    def run(self, *, t0_ms: int | None = None) -> ResearchReport:
        archive_sha256 = _archive_digest(Path(self.archive_path))
        if t0_ms is None:
            result = AcceptanceResult(
                Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
                ("day_window", "window_preregistration", "strategy_identity", "candidate_count", "cost_evidence"),
                0,
            )
            now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
            return ResearchReport(
                generated_at_ms=now_ms,
                archive_path=self.archive_path,
                archive_sha256=archive_sha256,
                t0_ms=None,
                development={"acceptance": _result_dict(result), "observations": 0},
                forward={"acceptance": _result_dict(result), "observations": 0},
                decision=Decision.INSUFFICIENT_EVIDENCE.value,
                reasons=result.reasons,
                evidence={"strategy_identity_hash": None, "candidate_count": self.candidate_count},
            )
        end_ms = t0_ms
        window = split_three_year_window(end_ms)
        candidate_evidence_sha256, preregistered_at_ms = _verify_candidate_manifest(
            self.candidate_evidence_path,
            strategy_identity=self.strategy_identity,
            t0_ms=end_ms,
            candidate_count=self.candidate_count,
        )
        cost_evidence_sha256 = _verify_cost_manifest(
            self.cost_evidence_path,
            archive_sha256=archive_sha256,
            records=self.records,
        )
        development = tuple(
            record for record in self.records
            if window.development_start_ms <= record.timestamp_ms < window.development_end_ms
        )
        forward = tuple(
            record for record in self.records
            if window.forward_start_ms <= record.timestamp_ms < window.forward_end_ms
        )
        dev_result = self._evaluate(
            development,
            window.development_start_ms,
            window.forward_start_ms,
            promotable=False,
        )
        forward_result = self._evaluate(
            forward,
            window.forward_start_ms,
            window.forward_end_ms,
            promotable=True,
            t0_ms=end_ms,
            preregistered_t0_ms=end_ms if candidate_evidence_sha256 else None,
            preregistered_at_ms=preregistered_at_ms,
            candidate_evidence_sha256=candidate_evidence_sha256,
            cost_evidence_sha256=cost_evidence_sha256,
        )
        # Development-period statistics are reported for inspection. Promotion
        # is determined by the frozen one-year forward period only.
        reasons = forward_result[1]
        decision = forward_result[0].decision.value
        now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
        return ResearchReport(
            generated_at_ms=now_ms,
            archive_path=self.archive_path,
            archive_sha256=archive_sha256,
            t0_ms=end_ms,
            development=dev_result[2],
            forward=forward_result[2],
            decision=decision,
            reasons=reasons,
            evidence={
                "strategy_identity_hash": self.strategy_identity.identity_hash if self.strategy_identity else None,
                "candidate_count": self.candidate_count,
                "candidate_manifest_sha256": candidate_evidence_sha256,
                "cost_manifest_sha256": cost_evidence_sha256,
                "preregistered_at_ms": preregistered_at_ms,
                "preregistered_t0_ms": end_ms if candidate_evidence_sha256 else None,
            },
        )

    def _evaluate(
        self,
        records: Sequence[ArchiveRecord],
        start_ms: int,
        end_ms: int,
        *,
        promotable: bool,
        t0_ms: int | None = None,
        preregistered_t0_ms: int | None = None,
        preregistered_at_ms: int | None = None,
        candidate_evidence_sha256: str | None = None,
        cost_evidence_sha256: str | None = None,
    ) -> tuple[AcceptanceResult, tuple[str, ...], dict[str, Any]]:
        reasons: list[str] = []
        if not records:
            result = AcceptanceResult(Decision.INSUFFICIENT_EVIDENCE, None, None, None, None, ("sample_size",), 0)
            return result, ("sample_size",), {"acceptance": _result_dict(result), "observations": 0}
        expected_days = max(1, (end_ms - start_ms) // 86_400_000)
        timestamps = _daily_starts(records)
        complete = (
            len(records) == expected_days
            and timestamps[0] == start_ms
            and timestamps[-1] == end_ms - 86_400_000
            and all(
                later - earlier == 86_400_000 for earlier, later in zip(timestamps, timestamps[1:])
            )
        )
        if not complete:
            reasons.append("data")
        costs = [record.fee_return + record.slippage_return for record in records]
        funding = [record.funding_return for record in records]
        gross = [record.gross_return for record in records]
        equity = [record.equity for record in records]
        initial_equity = records[0].initial_equity
        equity_path: list[float] | None = []
        previous_equity = initial_equity
        for record in records:
            path = record.equity_path
            if (
                previous_equity is None
                or record.initial_equity is None
                or not math.isclose(record.initial_equity, previous_equity, rel_tol=1e-9, abs_tol=1e-8)
                or path is None
                or record.equity_path_timestamps_ms is None
                or len(path) != INTRADAY_OBSERVATIONS_PER_DAY + 1
                or len(record.equity_path_timestamps_ms) != len(path)
                or record.equity_path_timestamps_ms[0] != record.timestamp_ms
                or record.equity_path_timestamps_ms[-1] != record.timestamp_ms + 86_400_000
                or any(
                    later - earlier != 900_000
                    for earlier, later in zip(record.equity_path_timestamps_ms, record.equity_path_timestamps_ms[1:])
                )
                or not math.isclose(path[0], record.initial_equity, rel_tol=1e-9, abs_tol=1e-8)
                or not math.isclose(path[-1], record.equity, rel_tol=1e-9, abs_tol=1e-8)
            ):
                equity_path = None
                break
            expected_equity = record.initial_equity * (
                1 + record.gross_return - record.fee_return - record.funding_return - record.slippage_return
            )
            if not math.isclose(expected_equity, record.equity, rel_tol=1e-6, abs_tol=1e-6):
                equity_path = None
                break
            if equity_path and math.isclose(equity_path[-1], path[0], rel_tol=1e-9, abs_tol=1e-8):
                equity_path.extend(path[1:])
            else:
                equity_path.extend(path)
            previous_equity = record.equity
        if equity_path == []:
            equity_path = None
        concentration_present = all(record.max_position_fraction is not None for record in records)
        concentration_passed = concentration_present and all(
            (record.max_position_fraction or 0) <= 0.12 for record in records
        )
        if promotable:
            result = evaluate_acceptance(
                gross,
                equity,
                costs=costs,
                funding=funding,
                data_complete=complete and equity_path is not None,
                cost_stress_passed=_stress_passed(records, funding=False, drawdown_limit=0.10),
                funding_stress_passed=_stress_passed(records, funding=True, drawdown_limit=0.10),
                concentration_passed=concentration_passed,
                day_starts_ms=timestamps,
                t0_ms=t0_ms,
                initial_equity=initial_equity,
                intraday_equity=equity_path,
                preregistered_t0_ms=preregistered_t0_ms,
                preregistered_at_ms=preregistered_at_ms,
                strategy_identity=self.strategy_identity,
                candidate_count=self.candidate_count,
                candidate_evidence_sha256=candidate_evidence_sha256,
                candidate_evidence_verified=candidate_evidence_sha256 is not None,
                cost_evidence_sha256=cost_evidence_sha256,
                cost_evidence_verified=cost_evidence_sha256 is not None,
                n_resamples=self.n_resamples,
                min_observations=expected_days,
                seed=self.seed,
                costs_complete=True,
            )
        else:
            result = AcceptanceResult(
                Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
                ("development_only",), len(records),
            )
        details = {
            "acceptance": _result_dict(result),
            "observations": len(records),
            "expected_observations": expected_days,
            "data_complete": complete,
            "costs": {
                "fees_and_slippage": cost_evidence_sha256 is not None,
                "funding": cost_evidence_sha256 is not None,
                "evidence_sha256": cost_evidence_sha256,
            },
            "stress": {
                "cost_multiplier": 1.5,
                "funding_adverse_multiplier": 1.5,
                "cost_passed": _stress_passed(records, funding=False, drawdown_limit=0.10),
                "funding_passed": _stress_passed(records, funding=True, drawdown_limit=0.10),
            },
            "concentration": {
                "field_present": concentration_present,
                "passed": concentration_passed,
            },
        }
        return result, tuple(dict.fromkeys((*reasons, *result.reasons))), details


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the cost aware three-year research protocol")
    parser.add_argument("archive", type=Path, help="CSV, JSONL, JSON, or directory containing archive files")
    parser.add_argument("--t0-ms", type=int, help="exclusive forward end UTC timestamp in milliseconds")
    parser.add_argument("--strategy-manifest", type=Path, help="frozen strategy identity JSON")
    parser.add_argument("--candidate-manifest", type=Path, help="pre-registered candidate search JSON")
    parser.add_argument("--cost-manifest", type=Path, help="auditable fill and funding ledger JSON")
    parser.add_argument("--candidate-count", type=int, help="number of pre-registered candidate strategies")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--resamples", type=int, default=20_000)
    parser.add_argument("--output", type=Path, help="write the report JSON to this path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        records = load_archive(args.archive)
        strategy_identity = _load_strategy_identity(args.strategy_manifest)
        report = ResearchRunner(
            records,
            archive_path=str(args.archive),
            candidate_count=args.candidate_count,
            strategy_identity=strategy_identity,
            candidate_evidence_path=str(args.candidate_manifest) if args.candidate_manifest else None,
            cost_evidence_path=str(args.cost_manifest) if args.cost_manifest else None,
            seed=args.seed,
            n_resamples=args.resamples,
        ).run(t0_ms=args.t0_ms)
    except (ArchiveFormatError, ValueError) as exc:
        print(json.dumps({"decision": Decision.INSUFFICIENT_EVIDENCE.value, "reasons": [str(exc)]}, ensure_ascii=False))
        return 2
    payload = json.dumps(report.as_dict(), ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if report.decision == Decision.PASSED.value else 2


if __name__ == "__main__":
    raise SystemExit(main())
