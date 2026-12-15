"""Reproducible research splits, frozen identities and acceptance statistics."""

from __future__ import annotations

import hashlib
import json
import math
import random
import calendar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping, Sequence


INTRADAY_OBSERVATIONS_PER_DAY = 96


def _canonical(value: Any) -> str:
    def normalize(item: Any) -> Any:
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise ValueError("decimal identity values must be finite")
            return str(item)
        if isinstance(item, Mapping):
            return {str(key): normalize(value) for key, value in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalize(value) for value in item]
        return item

    return json.dumps(normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _month_subtract(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 - months
    year, month_index = divmod(month_index, 12)
    month = month_index + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


@dataclass(frozen=True, slots=True)
class ThreeYearWindow:
    development_start_ms: int
    development_end_ms: int
    forward_start_ms: int
    forward_end_ms: int


def split_three_year_window(t0_ms: int) -> ThreeYearWindow:
    if not isinstance(t0_ms, int) or isinstance(t0_ms, bool) or t0_ms <= 0:
        raise ValueError("t0_ms must be a positive UTC millisecond timestamp")
    t0 = datetime.fromtimestamp(t0_ms / 1000, tz=UTC)
    forward_start = _month_subtract(t0, 12)
    development_start = _month_subtract(t0, 36)
    def to_ms(instant: datetime) -> int:
        return int(instant.timestamp() * 1000)

    return ThreeYearWindow(to_ms(development_start), to_ms(forward_start), to_ms(forward_start), t0_ms)


@dataclass(frozen=True, slots=True)
class StrategyIdentity:
    strategy_id: str
    version: str
    universe_hash: str
    features_hash: str
    portfolio_hash: str
    costs_hash: str
    risk_hash: str
    data_manifest_hash: str
    created_at_ms: int
    status: str
    identity_hash: str

    @classmethod
    def freeze(
        cls,
        *,
        strategy_id: str,
        version: str,
        universe: Mapping[str, Any],
        features: Mapping[str, Any],
        portfolio: Mapping[str, Any],
        costs: Mapping[str, Any],
        risk: Mapping[str, Any],
        data_manifest: Mapping[str, Any],
        created_at_ms: int,
    ) -> "StrategyIdentity":
        if (
            not isinstance(strategy_id, str) or not strategy_id
            or not isinstance(version, str) or not version
            or not isinstance(created_at_ms, int) or isinstance(created_at_ms, bool)
            or created_at_ms <= 0
        ):
            raise ValueError("strategy_id, version and positive created_at_ms are required")
        hashes = {
            "universe": _hash(universe),
            "features": _hash(features),
            "portfolio": _hash(portfolio),
            "costs": _hash(costs),
            "risk": _hash(risk),
            "data_manifest": _hash(data_manifest),
        }
        identity_hash = _hash({"strategy_id": strategy_id, "version": version, "created_at_ms": created_at_ms, **hashes})
        return cls(strategy_id, version, hashes["universe"], hashes["features"], hashes["portfolio"], hashes["costs"], hashes["risk"], hashes["data_manifest"], created_at_ms, "frozen", identity_hash)


class StrategyIdentityConflictError(ValueError):
    """A frozen strategy version was registered with different components."""


class PostgresStrategyRegistry:
    """Append-only registry backed by ``quant_v1.strategy_identities``."""

    _columns = (
        "strategy_id, version, universe_hash, features_hash, portfolio_hash, "
        "costs_hash, risk_hash, data_manifest_hash, created_at_ms, status, identity_hash"
    )

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @staticmethod
    def _from_row(row: Any) -> StrategyIdentity:
        if isinstance(row, Mapping):
            keys = (
                "strategy_id", "version", "universe_hash", "features_hash", "portfolio_hash",
                "costs_hash", "risk_hash", "data_manifest_hash", "created_at_ms", "status", "identity_hash",
            )
            values = [row[key] for key in keys]
        else:
            values = list(row)
        strategy_id, version, universe, features, portfolio, costs, risk, data, created, status, identity_hash = values
        component_hashes = {
            "universe": universe.strip(),
            "features": features.strip(),
            "portfolio": portfolio.strip(),
            "costs": costs.strip(),
            "risk": risk.strip(),
            "data_manifest": data.strip(),
        }
        expected_hash = _hash({
            "strategy_id": strategy_id, "version": version, "created_at_ms": int(created),
            **component_hashes,
        })
        if status != "frozen" or identity_hash.strip() != expected_hash:
            raise StrategyIdentityConflictError(f"stored strategy identity failed hash validation: {strategy_id}@{version}")
        return StrategyIdentity(
            strategy_id, version, component_hashes["universe"], component_hashes["features"],
            component_hashes["portfolio"], component_hashes["costs"], component_hashes["risk"],
            component_hashes["data_manifest"], int(created), status, expected_hash,
        )

    def register(self, identity: StrategyIdentity) -> StrategyIdentity:
        verified = self._from_row((
            identity.strategy_id, identity.version, identity.universe_hash, identity.features_hash,
            identity.portfolio_hash, identity.costs_hash, identity.risk_hash, identity.data_manifest_hash,
            identity.created_at_ms, identity.status, identity.identity_hash,
        ))
        if verified != identity:
            raise StrategyIdentityConflictError("strategy identity does not match its frozen component hashes")
        values = (
            identity.strategy_id, identity.version, identity.universe_hash, identity.features_hash,
            identity.portfolio_hash, identity.costs_hash, identity.risk_hash, identity.data_manifest_hash,
            identity.created_at_ms, identity.status, identity.identity_hash,
        )
        table = '"quant_v1"."strategy_identities"'
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} ({self._columns}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING " + self._columns,
                values,
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(
                    f"SELECT {self._columns} FROM {table} "
                    "WHERE identity_hash=%s OR (strategy_id=%s AND version=%s)",
                    (identity.identity_hash, identity.strategy_id, identity.version),
                )
                row = cursor.fetchone()
        if row is None:
            raise RuntimeError("strategy identity registration disappeared before verification")
        existing = self._from_row(row)
        if existing != identity:
            raise StrategyIdentityConflictError(
                f"strategy version is already frozen with different components: {identity.strategy_id}@{identity.version}"
            )
        return existing


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    lower_bound: float | None
    estimate: float
    resamples: int
    block_size: int
    candidate_count: int
    alpha: float
    evidence_sufficient: bool
    reason: str | None = None


def _annualized(returns: Sequence[float]) -> float:
    if not returns:
        raise ValueError("returns cannot be empty")
    log_sum = 0.0
    for value in returns:
        if not math.isfinite(value) or value <= -1:
            raise ValueError("returns must be finite and greater than -1")
        log_sum += math.log1p(value)
    return math.expm1(log_sum * 365 / len(returns))


def block_bootstrap_lower_bound(
    returns: Sequence[float],
    *,
    block_size: int = 7,
    n_resamples: int = 20_000,
    seed: int = 0,
    candidate_count: int = 1,
    alpha: float = 0.05,
) -> BootstrapResult:
    if any(isinstance(v, bool) for v in returns):
        raise ValueError("returns must be numeric values, not booleans")
    values = tuple(float(v) for v in returns)
    if not values or block_size < 1 or n_resamples < 1 or candidate_count < 1 or not 0 < alpha < 1:
        raise ValueError("invalid bootstrap arguments")
    if len(values) < block_size:
        raise ValueError("at least one complete block is required")
    rng = random.Random(seed)
    estimates: list[float] = []
    block_count = math.ceil(len(values) / block_size)
    for _ in range(n_resamples):
        sampled: list[float] = []
        for _ in range(block_count):
            start = rng.randrange(len(values))
            sampled.extend(values[(start + offset) % len(values)] for offset in range(block_size))
        estimates.append(_annualized(sampled[: len(values)]))
    estimates.sort()
    rank = math.floor((n_resamples + 1) * alpha / candidate_count)
    estimate = _annualized(values)
    if rank < 1:
        return BootstrapResult(None, estimate, n_resamples, block_size, candidate_count, alpha, False, "bootstrap_tail_precision")
    return BootstrapResult(estimates[rank - 1], estimate, n_resamples, block_size, candidate_count, alpha, True)


def maximum_drawdown(equity: Sequence[float]) -> float:
    if not equity or any(
        isinstance(v, bool) or not math.isfinite(float(v)) or float(v) <= 0 for v in equity
    ):
        raise ValueError("equity must contain positive finite values")
    peak = float(equity[0])
    drawdown = 0.0
    for raw in equity:
        current = float(raw)
        peak = max(peak, current)
        drawdown = max(drawdown, 1 - current / peak)
    return drawdown


def _identity_is_valid(identity: StrategyIdentity | None) -> bool:
    if identity is None or identity.status != "frozen":
        return False
    hashes = {
        "universe": identity.universe_hash,
        "features": identity.features_hash,
        "portfolio": identity.portfolio_hash,
        "costs": identity.costs_hash,
        "risk": identity.risk_hash,
        "data_manifest": identity.data_manifest_hash,
    }
    expected = _hash({
        "strategy_id": identity.strategy_id,
        "version": identity.version,
        "created_at_ms": identity.created_at_ms,
        **hashes,
    })
    return bool(identity.strategy_id and identity.version and identity.identity_hash == expected)


def _contains_in_order(values: Sequence[float], required: Sequence[float]) -> bool:
    """Return whether each required close appears in the ordered account path."""
    cursor = 0
    for value in values:
        if cursor < len(required) and math.isclose(
            float(value), float(required[cursor]), rel_tol=1e-9, abs_tol=1e-8
        ):
            cursor += 1
    return cursor == len(required)


class Decision(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True, slots=True)
class AcceptanceResult:
    decision: Decision
    net_return: float | None
    annualized_return: float | None
    lower_bound: float | None
    maximum_drawdown: float | None
    reasons: tuple[str, ...]
    observations: int


def evaluate_acceptance(
    returns: Sequence[float],
    equity: Sequence[float],
    *,
    costs: Sequence[float] | None = None,
    funding: Sequence[float] | None = None,
    data_complete: bool | None = None,
    cost_stress_passed: bool | None = None,
    funding_stress_passed: bool | None = None,
    concentration_passed: bool | None = None,
    day_starts_ms: Sequence[int] | None = None,
    t0_ms: int | None = None,
    intraday_equity: Sequence[float] | None = None,
    n_resamples: int = 20_000,
    min_observations: int = 365,
    seed: int = 0,
    candidate_count: int | None = None,
    costs_complete: bool = True,
    target_annualized_return: float = 0.08,
    drawdown_limit: float = 0.10,
    initial_equity: float | None = None,
    strategy_identity: StrategyIdentity | None = None,
    preregistered_t0_ms: int | None = None,
    preregistered_at_ms: int | None = None,
    candidate_evidence_sha256: str | None = None,
    candidate_evidence_verified: bool = False,
    cost_evidence_sha256: str | None = None,
    cost_evidence_verified: bool = False,
) -> AcceptanceResult:
    if any(isinstance(value, bool) for value in returns):
        raise ValueError("returns must be numeric values, not booleans")
    if any(isinstance(value, bool) for value in equity):
        raise ValueError("equity values must be numeric, not booleans")
    if costs is not None and any(isinstance(value, bool) for value in costs):
        raise ValueError("costs must be numeric values, not booleans")
    if funding is not None and any(isinstance(value, bool) for value in funding):
        raise ValueError("funding must be numeric values, not booleans")
    if intraday_equity is not None and any(isinstance(value, bool) for value in intraday_equity):
        raise ValueError("intraday equity values must be numeric, not booleans")
    gross = tuple(float(v) for v in returns)
    observations = len(gross)
    gaps: list[str] = []
    failures: list[str] = []
    if observations < min_observations:
        gaps.append("sample_size")
    if not costs_complete or costs is None or len(costs) != observations:
        gaps.append("costs")
    if funding is None or len(funding) != observations:
        gaps.append("funding")
    if data_complete is not True:
        gaps.append("data")
    if cost_stress_passed is None:
        gaps.append("cost_stress")
    elif cost_stress_passed is False:
        failures.append("cost_stress")
    if funding_stress_passed is None:
        gaps.append("funding_stress")
    elif funding_stress_passed is False:
        failures.append("funding_stress")
    if concentration_passed is None:
        gaps.append("concentration")
    elif concentration_passed is False:
        failures.append("concentration")
    if t0_ms is None or t0_ms <= 0:
        gaps.append("day_window")
        gaps.append("window_preregistration")
        gaps.append("strategy_identity")
    else:
        t0 = datetime.fromtimestamp(t0_ms / 1000, tz=UTC)
        start = _month_subtract(t0, 12)
        expected = tuple(range(int(start.timestamp() * 1000), t0_ms, 86_400_000))
        if (
            t0.hour != 0 or t0.minute != 0 or t0.second != 0 or t0.microsecond != 0
            or day_starts_ms is None
            or tuple(day_starts_ms) != expected
            or observations != len(expected)
        ):
            gaps.append("day_window")
        if preregistered_t0_ms != t0_ms:
            gaps.append("window_preregistration")
        if preregistered_at_ms is None or preregistered_at_ms <= 0:
            gaps.append("window_preregistration")
        elif preregistered_at_ms >= int(start.timestamp() * 1000):
            gaps.append("window_preregistration")
        if not _identity_is_valid(strategy_identity):
            gaps.append("strategy_identity")
        elif strategy_identity.created_at_ms >= int(start.timestamp() * 1000):
            gaps.append("strategy_identity")
        if strategy_identity is not None and preregistered_at_ms is not None:
            if strategy_identity.created_at_ms > preregistered_at_ms:
                gaps.append("strategy_identity")
    if (
        candidate_count is None
        or isinstance(candidate_count, bool)
        or not isinstance(candidate_count, int)
        or candidate_count < 1
        or not candidate_evidence_verified
        or candidate_evidence_sha256 is None
        or len(candidate_evidence_sha256) != 64
        or any(character not in "0123456789abcdef" for character in candidate_evidence_sha256.lower())
    ):
        gaps.append("candidate_count")
    if (
        not cost_evidence_verified
        or cost_evidence_sha256 is None
        or len(cost_evidence_sha256) != 64
        or any(character not in "0123456789abcdef" for character in cost_evidence_sha256.lower())
    ):
        gaps.append("cost_evidence")
    if len(equity) != observations:
        gaps.append("equity_length")
    if initial_equity is None:
        gaps.append("initial_equity")
    elif isinstance(initial_equity, bool) or not math.isfinite(float(initial_equity)) or float(initial_equity) <= 0:
        raise ValueError("initial_equity must be a positive finite value")
    if intraday_equity is None or len(intraday_equity) < observations * INTRADAY_OBSERVATIONS_PER_DAY + 1:
        gaps.append("intraday_equity")
    if gaps:
        return AcceptanceResult(
            Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
            tuple(dict.fromkeys(gaps + failures)), observations
        )
    fee_values = tuple(float(value) for value in costs or ())
    funding_values = tuple(float(value) for value in funding or ())
    if any(not math.isfinite(value) or value < 0 for value in fee_values):
        raise ValueError("daily costs must be finite and non-negative")
    if any(not math.isfinite(value) for value in funding_values):
        raise ValueError("daily funding must be finite")
    values = tuple(r - fee - funding_rate for r, fee, funding_rate in zip(gross, fee_values, funding_values))
    if any(not math.isfinite(value) or value <= -1 for value in values):
        raise ValueError("net daily returns must be finite and greater than -1")
    equity_values = tuple(float(value) for value in equity)
    path_values = tuple(float(value) for value in intraday_equity or ())
    if any(not math.isfinite(value) or value <= 0 for value in equity_values + path_values):
        raise ValueError("equity values must be positive and finite")
    if not math.isclose(path_values[0], float(initial_equity), rel_tol=1e-9, abs_tol=1e-8):
        return AcceptanceResult(
            Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
            ("equity_path_reconciliation",), observations
        )
    if not math.isclose(path_values[-1], equity_values[-1], rel_tol=1e-9, abs_tol=1e-8):
        return AcceptanceResult(
            Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
            ("equity_path_reconciliation",), observations
        )
    if not _contains_in_order(path_values, equity_values):
        return AcceptanceResult(
            Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
            ("equity_path_reconciliation",), observations
        )
    previous_equity = float(initial_equity)
    for expected_return, actual_equity in zip(values, equity_values):
        expected_equity = previous_equity * (1 + expected_return)
        if not math.isclose(expected_equity, actual_equity, rel_tol=1e-6, abs_tol=1e-6):
            return AcceptanceResult(
                Decision.INSUFFICIENT_EVIDENCE, None, None, None, None,
                ("equity_return_reconciliation",), observations
            )
        previous_equity = actual_equity
    dd = maximum_drawdown(path_values)
    bootstrap = block_bootstrap_lower_bound(values, n_resamples=n_resamples, seed=seed, candidate_count=candidate_count)
    annualized = bootstrap.estimate
    if dd > drawdown_limit:
        failures.append("maximum_drawdown")
    if annualized < target_annualized_return:
        failures.append("annualized_return")
    if not bootstrap.evidence_sufficient:
        gaps.append(bootstrap.reason or "bootstrap")
    elif bootstrap.lower_bound is None or bootstrap.lower_bound <= 0:
        failures.append("lower_bound")
    reasons = tuple(dict.fromkeys(gaps + failures))
    decision = Decision.INSUFFICIENT_EVIDENCE if gaps else (Decision.FAILED if failures else Decision.PASSED)
    net_return = math.prod(1.0 + value for value in values) - 1.0
    return AcceptanceResult(decision, net_return, annualized, bootstrap.lower_bound, dd, reasons, observations)


__all__ = ["AcceptanceResult", "BootstrapResult", "Decision", "INTRADAY_OBSERVATIONS_PER_DAY", "PostgresStrategyRegistry", "StrategyIdentity", "StrategyIdentityConflictError", "ThreeYearWindow", "block_bootstrap_lower_bound", "evaluate_acceptance", "maximum_drawdown", "split_three_year_window"]
