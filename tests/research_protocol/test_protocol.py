from __future__ import annotations

from datetime import UTC, date, datetime, timezone
import hashlib

import pytest

from packages.research_protocol import (
    Decision,
    StrategyIdentity,
    evaluate_acceptance,
    maximum_drawdown,
    split_three_year_window,
    block_bootstrap_lower_bound,
)


def _identity(t0_ms: int) -> StrategyIdentity:
    forward_start = int(datetime.fromtimestamp(t0_ms / 1000, UTC).timestamp() * 1000) - 365 * 86_400_000
    created_at_ms = forward_start - 10 * 86_400_000
    return StrategyIdentity.freeze(
        strategy_id="test-strategy",
        version="1",
        universe={"top_n": 50},
        features={"periods": ["15m", "1h", "4h", "1d"]},
        portfolio={"gross_limit": "1.5"},
        costs={"fee_source": "fills"},
        risk={"drawdown_limit": "0.1"},
        data_manifest={"sha256": "a" * 64},
        created_at_ms=created_at_ms,
    )


def _valid_evidence_kwargs(
    gross_returns: list[float],
    *,
    t0_ms: int,
    costs: list[float] | None = None,
    funding: list[float] | None = None,
) -> dict[str, object]:
    t0 = datetime.fromtimestamp(t0_ms / 1000, UTC)
    start = t0.replace(year=t0.year - 1)
    day_starts = [int((start.timestamp() + index * 86_400) * 1000) for index in range(len(gross_returns))]
    costs = costs or [0.0] * len(gross_returns)
    funding = funding or [0.0] * len(gross_returns)
    initial = 1000.0
    equity = []
    path = [initial]
    balance = initial
    for gross, fee, funding_cost in zip(gross_returns, costs, funding):
        value = gross - fee - funding_cost
        start_balance = balance
        balance *= 1 + value
        equity.append(balance)
        path.extend(
            start_balance + (balance - start_balance) * step / 96
            for step in range(1, 97)
        )
    strategy_identity = _identity(t0_ms)
    return {
        "costs": costs,
        "funding": funding,
        "data_complete": True,
        "cost_stress_passed": True,
        "funding_stress_passed": True,
        "concentration_passed": True,
        "day_starts_ms": day_starts,
        "t0_ms": t0_ms,
        "initial_equity": initial,
        "intraday_equity": path,
        "strategy_identity": strategy_identity,
        "preregistered_t0_ms": t0_ms,
        "preregistered_at_ms": strategy_identity.created_at_ms + 1,
        "candidate_count": 1,
        "candidate_evidence_sha256": hashlib.sha256(b"candidate manifest").hexdigest(),
        "candidate_evidence_verified": True,
        "cost_evidence_sha256": hashlib.sha256(b"cost ledger").hexdigest(),
        "cost_evidence_verified": True,
        "n_resamples": 100,
        "min_observations": len(gross_returns),
        "_test_equity": equity,
    }


def test_three_year_window_uses_calendar_months_and_left_closed_right_open_ranges() -> None:
    t0 = int(datetime(2024, 2, 29, tzinfo=UTC).timestamp() * 1000)
    window = split_three_year_window(t0)

    assert window.forward_end_ms == t0
    assert datetime.fromtimestamp(window.forward_start_ms / 1000, timezone.utc).date() == date(2023, 2, 28)
    assert datetime.fromtimestamp(window.development_start_ms / 1000, timezone.utc).date() == date(2021, 2, 28)
    assert window.development_end_ms == window.forward_start_ms
    assert window.forward_end_ms - window.forward_start_ms == 366 * 86_400_000


def test_strategy_identity_freeze_is_stable_and_contains_each_contract_hash() -> None:
    identity = StrategyIdentity.freeze(
        strategy_id="cross-sectional",
        version="0.1.0",
        universe={"top_n": 50},
        features={"timeframes": ["15m", "1h", "4h", "1d"]},
        portfolio={"gross_limit": "1.5"},
        costs={"fee_bps": "4"},
        risk={"drawdown_limit": "0.1"},
        data_manifest={"candles": "sha256:abc"},
        created_at_ms=1_700_000_000_000,
    )

    assert identity.status == "frozen"
    assert identity.identity_hash == StrategyIdentity.freeze(
        strategy_id="cross-sectional",
        version="0.1.0",
        universe={"top_n": 50},
        features={"timeframes": ["15m", "1h", "4h", "1d"]},
        portfolio={"gross_limit": "1.5"},
        costs={"fee_bps": "4"},
        risk={"drawdown_limit": "0.1"},
        data_manifest={"candles": "sha256:abc"},
        created_at_ms=1_700_000_000_000,
    ).identity_hash
    assert len(identity.universe_hash) == 64


def test_block_bootstrap_returns_reproducible_single_sided_lower_bound() -> None:
    returns = [0.001] * 35
    first = block_bootstrap_lower_bound(returns, block_size=7, n_resamples=300, seed=7)
    second = block_bootstrap_lower_bound(returns, block_size=7, n_resamples=300, seed=7)

    assert first == second
    assert first.lower_bound > 0
    assert first.resamples == 300


def test_multiple_candidate_correction_never_raises_the_lower_bound() -> None:
    returns = [0.002, -0.001, 0.001, 0.003, -0.002, 0.001, 0.002] * 15
    uncorrected = block_bootstrap_lower_bound(returns, n_resamples=20_000, seed=11, candidate_count=1)
    corrected = block_bootstrap_lower_bound(returns, n_resamples=20_000, seed=11, candidate_count=10)

    assert corrected.lower_bound <= uncorrected.lower_bound


def test_bootstrap_reports_insufficient_tail_resolution_for_many_candidates() -> None:
    result = block_bootstrap_lower_bound(
        [0.001] * 365,
        n_resamples=20_000,
        candidate_count=1_001,
        seed=7,
    )

    assert result.lower_bound is None
    assert result.evidence_sufficient is False
    assert result.reason == "bootstrap_tail_precision"


def test_maximum_drawdown_includes_the_initial_equity_peak() -> None:
    assert maximum_drawdown([1000.0, 900.0, 1080.0]) == pytest.approx(0.10)


def test_acceptance_rejects_drawdown_over_limit_even_when_return_is_positive() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.10, -0.20] + [0.001] * 363
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    path = kwargs["intraday_equity"]
    kwargs["intraday_equity"] = [path[0], 1100.0, *path[1:]]
    result = evaluate_acceptance(returns, equity, seed=3, **kwargs)

    assert result.decision is Decision.FAILED
    assert "maximum_drawdown" in result.reasons


def test_acceptance_marks_missing_cost_evidence_as_insufficient() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    kwargs["costs"] = None
    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "costs" in result.reasons


def test_acceptance_subtracts_fee_and_funding_before_annualizing_net_return() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.01] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0, costs=[0.002] * 365, funding=[0.001] * 365)
    equity = kwargs.pop("_test_equity")
    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.net_return == pytest.approx((1.007**365) - 1)
    assert result.annualized_return == pytest.approx((1.007**365) - 1)


def test_acceptance_rejects_partial_cost_series_as_insufficient_evidence() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    kwargs["costs"] = [0.0001] * 364
    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "costs" in result.reasons


def test_acceptance_requires_cost_funding_and_stress_evidence() -> None:
    result = evaluate_acceptance(
        [0.001] * 365,
        [100.0] * 365,
        n_resamples=100,
        min_observations=365,
    )

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert {
        "costs", "funding", "data", "cost_stress", "funding_stress", "concentration",
        "day_window", "window_preregistration", "strategy_identity", "candidate_count",
        "cost_evidence", "initial_equity", "intraday_equity",
    }.issubset(result.reasons)


def test_acceptance_fails_when_cost_stress_test_fails() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    kwargs["cost_stress_passed"] = False
    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.decision is Decision.FAILED
    assert "cost_stress" in result.reasons


def test_acceptance_checks_contiguous_utc_daily_observations() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    kwargs["day_starts_ms"] = kwargs["day_starts_ms"][1:]
    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "day_window" in result.reasons


def test_acceptance_rejects_returns_that_conflict_with_flat_equity() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.01] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    kwargs.pop("_test_equity")
    flat_equity = [1000.0] * 365
    kwargs["intraday_equity"] = [1000.0] * (365 * 96 + 1)

    result = evaluate_acceptance(returns, flat_equity, **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert result.reasons == ("equity_return_reconciliation",)


def test_acceptance_requires_initial_and_intraday_equity_path() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")
    kwargs["initial_equity"] = None
    kwargs["intraday_equity"] = None

    result = evaluate_acceptance(returns, equity, **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "initial_equity" in result.reasons
    assert "intraday_equity" in result.reasons


def test_acceptance_requires_one_equity_close_per_return() -> None:
    t0 = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp() * 1000)
    returns = [0.001] * 365
    kwargs = _valid_evidence_kwargs(returns, t0_ms=t0)
    equity = kwargs.pop("_test_equity")

    result = evaluate_acceptance(returns, equity[:-1], **kwargs)

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "equity_length" in result.reasons
