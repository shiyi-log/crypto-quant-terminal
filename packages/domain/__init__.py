"""New trading domain contracts.

This package contains immutable, transport safe contracts used by the new
research and paper execution stack. It has no database or exchange imports.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, computed_field

ZERO = Decimal("0")
MAX_GROSS_EXPOSURE = Decimal("1.5")
MAX_SIDE_EXPOSURE = Decimal("0.75")
MAX_ONE_SIDED_EXPOSURE = Decimal("0.5")
MAX_SYMBOL_EXPOSURE = Decimal("0.12")
DAY_LOSS_LIMIT = Decimal("0.02")
DRAWDOWN_LIMIT = Decimal("0.10")
MIN_LISTING_AGE_MS = 90 * 24 * 60 * 60 * 1000
INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}
TIMEFRAME_WEIGHTS = {
    "15m": Decimal("0.1"),
    "1h": Decimal("0.2"),
    "4h": Decimal("0.3"),
    "1d": Decimal("0.4"),
}


class DomainModel(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )


class Position(DomainModel):
    symbol: str = Field(min_length=1)
    side: Literal["long", "short"]
    quantity: Decimal = Field(gt=ZERO)
    entry_price: Decimal = Field(gt=ZERO)


class Account(DomainModel):
    positions: tuple[Position, ...] | None = None
    account_id: str | None = None
    equity: Decimal | None = Field(default=None, ge=ZERO)
    day_start_equity: Decimal | None = Field(default=None, ge=ZERO)
    peak_equity: Decimal | None = Field(default=None, ge=ZERO)
    currency: str | None = None
    margin_mode: Literal["isolated"] | None = None
    as_of_ms: int | None = Field(default=None, ge=0)


class SymbolObservation(DomainModel):
    symbol: str = Field(min_length=1)
    as_of_ms: int = Field(ge=0)
    listed_at_ms: int = Field(ge=0)
    price: Decimal = Field(gt=ZERO)
    volume_24h_usdt: Decimal = Field(ge=ZERO)
    returns_by_timeframe: dict[str, Decimal]
    vol_by_timeframe: dict[str, Decimal]
    quantity_step: Decimal = Field(gt=ZERO)
    min_quantity: Decimal = Field(gt=ZERO)
    min_notional: Decimal = Field(gt=ZERO)
    tick_size: Decimal = Field(gt=ZERO)
    tradable: bool = True
    liquid: bool = True
    extreme_volatility: bool = False
    complete: bool = True


class Signal(DomainModel):
    symbol: str = Field(min_length=1)
    as_of_ms: int = Field(ge=0)
    score: Decimal
    side: Literal["long", "short", "flat"]
    rank: int = Field(ge=1)


class Target(DomainModel):
    symbol: str = Field(min_length=1)
    side: Literal["long", "short"]
    quantity: Decimal = Field(gt=ZERO)
    price: Decimal = Field(gt=ZERO)

    @computed_field
    @property
    def notional(self) -> Decimal:
        return self.quantity * self.price


class Portfolio(DomainModel):
    targets: tuple[Target, ...] = ()
    equity: Decimal = Field(ge=ZERO)
    as_of_ms: int | None = Field(default=None, ge=0)

    @property
    def long_notional(self) -> Decimal:
        return sum((target.notional for target in self.targets if target.side == "long"), ZERO)

    @property
    def short_notional(self) -> Decimal:
        return sum((target.notional for target in self.targets if target.side == "short"), ZERO)

    @property
    def gross_notional(self) -> Decimal:
        return self.long_notional + self.short_notional


class RiskInputs(DomainModel):
    data_fresh: StrictBool = False
    data_complete: StrictBool = False
    ledger_reconciled: StrictBool = False
    orders_reconciled: StrictBool = False
    balances_reconciled: StrictBool = False
    positions_reconciled: StrictBool = False
    protection_known: StrictBool = False
    market_connected: StrictBool = False
    exchange_connected: StrictBool = False


class RiskDecision(DomainModel):
    mode: Literal["normal", "reduce_only"]
    allow_increase: bool
    reasons: tuple[str, ...] = ()
    daily_loss: Decimal | None = Field(default=None, ge=ZERO)
    drawdown: Decimal | None = Field(default=None, ge=ZERO)
    cancel_opening_orders: bool
    maintain_protection: bool
