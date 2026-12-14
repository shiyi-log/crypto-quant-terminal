from __future__ import annotations

from datetime import UTC, date, datetime, timezone

import pytest

from packages.research_protocol import (
    Decision,
    StrategyIdentity,
    evaluate_acceptance,
    maximum_drawdown,
    split_three_year_window,
    block_bootstrap_lower_bound,
)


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
    returns = [0.002] * 365
    equity = [100.0, 110.0, 90.0, 92.0]

    result = evaluate_acceptance(
        returns,
        equity,
        costs=[0.0] * len(returns),
        funding=[0.0] * len(returns),
        n_resamples=200,
        min_observations=30,
        seed=3,
        data_complete=True,
        cost_stress_passed=True,
        funding_stress_passed=True,
        concentration_passed=True,
    )

    assert result.decision is Decision.FAILED
    assert "maximum_drawdown" in result.reasons


def test_acceptance_marks_missing_cost_evidence_as_insufficient() -> None:
    result = evaluate_acceptance(
        [0.001] * 30,
        [100.0, 100.1],
        n_resamples=100,
        min_observations=30,
        costs=None,
        funding=[0.0] * 30,
        data_complete=True,
        cost_stress_passed=True,
        funding_stress_passed=True,
        concentration_passed=True,
    )

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "costs" in result.reasons


def test_acceptance_subtracts_fee_and_funding_before_annualizing_net_return() -> None:
    result = evaluate_acceptance(
        [0.01] * 30,
        [100.0, 100.1],
        costs=[0.002] * 30,
        funding=[0.001] * 30,
        n_resamples=100,
        min_observations=30,
        data_complete=True,
        cost_stress_passed=True,
        funding_stress_passed=True,
        concentration_passed=True,
    )

    assert result.net_return == pytest.approx((1.007**30) - 1)
    assert result.annualized_return == pytest.approx((1.007**365) - 1)


def test_acceptance_rejects_partial_cost_series_as_insufficient_evidence() -> None:
    result = evaluate_acceptance(
        [0.001] * 30,
        [100.0, 100.1],
        costs=[0.0001] * 29,
        funding=[0.0] * 30,
        n_resamples=100,
        min_observations=30,
        data_complete=True,
        cost_stress_passed=True,
        funding_stress_passed=True,
        concentration_passed=True,
    )

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "costs" in result.reasons


def test_acceptance_requires_cost_funding_and_stress_evidence() -> None:
    result = evaluate_acceptance(
        [0.001] * 30,
        [100.0, 100.1],
        n_resamples=100,
        min_observations=30,
    )

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert set(result.reasons) == {"costs", "funding", "data", "cost_stress", "funding_stress", "concentration"}


def test_acceptance_fails_when_cost_stress_test_fails() -> None:
    result = evaluate_acceptance(
        [0.001] * 30,
        [100.0, 100.1],
        costs=[0.0] * 30,
        funding=[0.0] * 30,
        n_resamples=100,
        min_observations=30,
        data_complete=True,
        cost_stress_passed=False,
        funding_stress_passed=True,
        concentration_passed=True,
    )

    assert result.decision is Decision.FAILED
    assert "cost_stress" in result.reasons


def test_acceptance_checks_contiguous_utc_daily_observations() -> None:
    t0 = int(datetime(2024, 1, 3, tzinfo=UTC).timestamp() * 1000)
    starts = [t0 - 3 * 86_400_000, t0 - 2 * 86_400_000, t0 - 86_400_000]
    result = evaluate_acceptance(
        [0.001] * 3,
        [100.0, 100.1],
        costs=[0.0] * 3,
        funding=[0.0] * 3,
        n_resamples=100,
        min_observations=3,
        data_complete=True,
        cost_stress_passed=True,
        funding_stress_passed=True,
        concentration_passed=True,
        day_starts_ms=[starts[0], starts[2]],
        t0_ms=t0,
    )

    assert result.decision is Decision.INSUFFICIENT_EVIDENCE
    assert "day_window" in result.reasons
