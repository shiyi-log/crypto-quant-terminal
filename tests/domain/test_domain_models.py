from decimal import Decimal

import pytest
from pydantic import ValidationError

from packages.domain import Account, Portfolio, Target


def test_account_defaults_are_unknown_instead_of_fabricated():
    account = Account()
    assert account.equity is None
    assert account.day_start_equity is None
    assert account.peak_equity is None
    assert account.account_id is None
    assert account.positions is None


def test_portfolio_exposure_properties():
    portfolio = Portfolio(
        equity=Decimal("1000"),
        targets=(
            Target(symbol="AAAUSDT", side="long", quantity=Decimal("1"), price=Decimal("100")),
            Target(symbol="BBBUSDT", side="short", quantity=Decimal("2"), price=Decimal("50")),
        ),
    )
    assert portfolio.long_notional == Decimal("100")
    assert portfolio.short_notional == Decimal("100")
    assert portfolio.gross_notional == Decimal("200")


def test_target_rejects_non_positive_values():
    with pytest.raises(ValidationError):
        Target(symbol="AAAUSDT", side="long", quantity=Decimal("0"), price=Decimal("100"))
