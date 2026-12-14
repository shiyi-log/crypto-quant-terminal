from decimal import Decimal

import pytest
from pydantic import ValidationError

from packages.domain import Account, Portfolio, RiskInputs, Target
from packages.risk import evaluate_risk


HEALTHY = RiskInputs(
    data_fresh=True,
    data_complete=True,
    ledger_reconciled=True,
    orders_reconciled=True,
    balances_reconciled=True,
    positions_reconciled=True,
    protection_known=True,
    market_connected=True,
    exchange_connected=True,
)


def healthy_account(equity="1000", day_start="1000", peak="1000"):
    return Account(
        account_id="test-account",
        equity=Decimal(equity),
        day_start_equity=Decimal(day_start),
        peak_equity=Decimal(peak),
        currency="USDT",
        margin_mode="isolated",
        as_of_ms=1_800_000_000_000,
    )


@pytest.mark.parametrize(
    ("equity", "day_start", "peak", "daily_loss", "drawdown", "reasons"),
    [
        ("1010", "1000", "1010", "0", "0", ()),
        ("980.01", "1000", "1000", "0.01999", "0.01999", ()),
        ("980", "1000", "1000", "0.02", "0.02", ("daily_loss_limit",)),
        ("900.01", "900", "1000", "0", "0.09999", ()),
        ("900", "900", "1000", "0", "0.10", ("drawdown_limit",)),
        ("882", "900", "980", "0.02", "0.10", ("daily_loss_limit", "drawdown_limit")),
        ("0", "900", "980", "1", "1", ("daily_loss_limit", "drawdown_limit")),
    ],
)
def test_account_thresholds(equity, day_start, peak, daily_loss, drawdown, reasons):
    account = healthy_account(equity, day_start, peak)
    decision = evaluate_risk(account, HEALTHY)

    assert decision.mode == ("reduce_only" if reasons else "normal")
    assert decision.allow_increase == (not reasons)
    assert decision.cancel_opening_orders == bool(reasons)
    assert decision.maintain_protection
    assert decision.reasons == reasons
    assert decision.daily_loss == Decimal(daily_loss)
    assert decision.drawdown == Decimal(drawdown)


def test_invalid_baselines_prevent_opening():
    invalid = healthy_account(day_start="0", peak="0")
    decision = evaluate_risk(invalid, HEALTHY)
    assert not decision.allow_increase
    assert decision.reasons == ("invalid_day_start_equity", "invalid_peak_equity")


def test_default_checks_fail_closed_and_decision_is_immutable():
    decision = evaluate_risk(healthy_account(), RiskInputs())
    assert not decision.allow_increase
    assert decision.reasons == (
        "data_stale",
        "data_incomplete",
        "ledger_unreconciled",
        "orders_unreconciled",
        "balances_unreconciled",
        "positions_unreconciled",
        "protection_unknown",
        "market_disconnected",
        "exchange_disconnected",
    )
    with pytest.raises(ValidationError):
        decision.allow_increase = True


@pytest.mark.parametrize("field", RiskInputs.model_fields)
def test_each_failed_operational_check_freezes_new_exposure(field):
    decision = evaluate_risk(healthy_account(), HEALTHY.model_copy(update={field: False}))
    assert len(decision.reasons) == 1
    assert decision.mode == "reduce_only"
    assert not decision.allow_increase
    assert decision.cancel_opening_orders and decision.maintain_protection
    assert evaluate_risk(healthy_account(), HEALTHY).mode == "normal"


def positions(side, count, notional):
    return tuple(
        Target(
            symbol=f"{side.upper()}{i}USDT",
            side=side,
            quantity=Decimal("1"),
            price=Decimal(notional),
        )
        for i in range(count)
    )


@pytest.mark.parametrize(
    ("targets", "reasons"),
    [
        ((), ()),
        (positions("long", 1, "120"), ()),
        (positions("short", 1, "120.01"), ("symbol_exposure_limit",)),
        (positions("long", 1, "65") * 2, ("symbol_exposure_limit",)),
        (positions("long", 10, "50"), ()),
        (positions("short", 10, "50.01"), ("one_sided_exposure_limit",)),
        (positions("long", 10, "75") + positions("short", 10, "75"), ()),
        (positions("long", 1, "50") + positions("short", 10, "75.01"), ("side_exposure_limit",)),
        (
            positions("long", 10, "75.01") + positions("short", 10, "75"),
            ("gross_exposure_limit", "side_exposure_limit"),
        ),
    ],
)
def test_exposure_limits_are_checked_against_equity(targets, reasons):
    decision = evaluate_risk(
        healthy_account(),
        HEALTHY,
        Portfolio(targets=targets, equity=Decimal("1000"), as_of_ms=1_800_000_000_000),
    )
    assert decision.reasons == reasons
    assert decision.allow_increase == (not reasons)


def test_rejects_ambiguous_check_values():
    with pytest.raises(ValidationError):
        RiskInputs(protection_known="yes")


def test_uses_current_account_equity_and_keeps_all_breaches():
    # 目标按旧权益 1000 计算时合规，账户跌至 900 后同一目标超限。
    portfolio = Portfolio(targets=positions("long", 1, "110"), equity=Decimal("1000"))
    account = healthy_account(equity="900")
    checks = HEALTHY.model_copy(update={"protection_known": False})
    decision = evaluate_risk(account, checks, portfolio)
    assert decision.reasons == (
        "daily_loss_limit",
        "drawdown_limit",
        "protection_unknown",
        "symbol_exposure_limit",
    )
    assert decision.mode == "reduce_only"


def test_unknown_account_financials_are_null_and_fail_closed():
    decision = evaluate_risk(Account(), HEALTHY)
    assert decision.mode == "reduce_only"
    assert decision.daily_loss is None
    assert decision.drawdown is None
    assert decision.reasons == (
        "account_equity_unknown",
        "day_start_equity_unknown",
        "peak_equity_unknown",
    )
