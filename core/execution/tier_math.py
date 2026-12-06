"""Exact USDT-M maintenance arithmetic, independent of ambient Decimal precision.

Decimal is the public monetary representation. Fractions retain exact ratios
internally so rounding cannot turn a just-safe position into a liquidation.
"""
from __future__ import annotations

from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from fractions import Fraction
from typing import Protocol, Sequence, TypeVar


class MarginTier(Protocol):
    """Half-open notional band with Binance's cumulative deduction (cum)."""

    notional_lower: Decimal
    notional_upper: Decimal
    mm_rate: Decimal
    maintenance_amount: Decimal


Tier = TypeVar('Tier', bound=MarginTier)


def require_decimal(value: Decimal, name: str, *, positive: bool = False) -> None:
    """Reject floats, non-finite money and invalid signs before arithmetic."""
    # Decimal(float) would preserve binary approximation, so never coerce inputs.
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f'{name} must be a finite Decimal')
    # Zero is permitted for fees/notional, but never for leverage, quantity or ticks.
    if value < 0 or (positive and value == 0):
        raise ValueError(f'{name} must be {"positive" if positive else "non-negative"}')


def fraction_to_decimal(value: Fraction) -> Decimal:
    """Return finite decimals exactly and round repeating ratios half-even."""
    # A reduced denominator containing only 2 and 5 has a finite decimal expansion.
    denominator = value.denominator
    twos = fives = 0
    # Count powers of two without invoking the caller's Decimal context.
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    # Count powers of five to determine the exact base-ten scale.
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    # Construct a Decimal tuple directly, preserving even sub-context precision.
    if denominator == 1:
        scale = max(twos, fives)
        coefficient = value.numerator * 2 ** (scale - twos) * 5 ** (scale - fives)
        digits = tuple(int(digit) for digit in str(abs(coefficient)))
        return Decimal((int(coefficient < 0), digits, -scale))
    # Reporting precision, rounding and traps are independent of caller settings.
    context = Context(
        prec=max(80, len(str(abs(value.numerator))) + len(str(value.denominator))),
        rounding=ROUND_HALF_EVEN,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        clamp=0,
        flags=[],
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )
    return context.divide(Decimal(value.numerator), Decimal(value.denominator))


def _contains_notional(tier: MarginTier, notional: Decimal | Fraction) -> bool:
    return tier.notional_lower <= notional < tier.notional_upper


def _validate_maintenance_tiers(tiers: Sequence[MarginTier]) -> None:
    """Require contiguous bands with an unbroken maintenance margin function."""
    if not tiers:
        raise ValueError('maintenance tiers must not be empty')
    previous = None
    for tier in tiers:
        require_decimal(tier.notional_lower, 'notional_lower')
        require_decimal(tier.mm_rate, 'mm_rate')
        require_decimal(tier.maintenance_amount, 'maintenance_amount')
        if (not isinstance(tier.notional_upper, Decimal) or tier.notional_upper.is_nan()
                or tier.notional_upper <= tier.notional_lower or tier.mm_rate >= 1):
            raise ValueError('invalid maintenance band')
        if previous is None:
            if tier.notional_lower != 0 or tier.maintenance_amount != 0:
                raise ValueError('first maintenance band must start at zero with zero cum')
        else:
            if previous.notional_upper != tier.notional_lower or previous.mm_rate > tier.mm_rate:
                raise ValueError('maintenance tiers must be contiguous and nondecreasing')
            expected = (Fraction(previous.maintenance_amount) + Fraction(tier.notional_lower)
                        * (Fraction(tier.mm_rate) - Fraction(previous.mm_rate)))
            if Fraction(tier.maintenance_amount) != expected:
                raise ValueError('maintenance tiers have discontinuous cumulative amounts')
        previous = tier


def solve_isolated_liquidation(
    tiers: Sequence[Tier], *, signed_quantity: Fraction, bankruptcy_price: Fraction,
) -> tuple[Fraction, Tier]:
    """Solve the exact isolated threshold and identify its maintenance band.

    The caller supplies validated position inputs. Equity at price p is
    signed_quantity × (p - bankruptcy_price). Maintenance uses the notional
    at p and the chosen band's cumulative deduction.
    """
    _validate_maintenance_tiers(tiers)
    quantity = abs(signed_quantity)
    for tier in tiers:
        candidate = (
            signed_quantity * bankruptcy_price - Fraction(tier.maintenance_amount)
        ) / (signed_quantity - quantity * Fraction(tier.mm_rate))
        if _contains_notional(tier, candidate * quantity):
            return candidate, tier

    # Fully collateralized longs can have no positive liquidation price.
    if signed_quantity > 0 and bankruptcy_price <= 0:
        return Fraction(0), tiers[0]
    raise ValueError('no liquidation price is covered by the maintenance tiers')


def exact_margin_offset(
    notional: Decimal,
    maintenance_margin_ratio: Decimal,
    cumulative_maintenance_usdt: Decimal,
) -> Fraction:
    """Return notional * mmr - cum without Decimal context rounding.

    Keep the signed result and original Fraction return type: snapshot validators
    use a negative result to reject incoherent maintenance schedules.
    """
    # Never round before subtracting cum, especially at tier boundaries.
    return (Fraction(notional) * Fraction(maintenance_margin_ratio)
            - Fraction(cumulative_maintenance_usdt))


def maintenance_margin(
    notional: Decimal,
    maintenance_margin_ratio: Decimal,
    cumulative_maintenance_usdt: Decimal = Decimal('0'),
) -> Decimal:
    """Calculate Binance maintenance margin: notional * rate - cum."""
    # Negative or non-finite notional cannot identify a valid maintenance band.
    require_decimal(notional, 'notional')
    # Rates are decimal fractions (0.004 means 0.4 percent).
    require_decimal(maintenance_margin_ratio, 'maintenance_margin_ratio')
    # A rate of one or more makes the long liquidation denominator non-positive.
    if maintenance_margin_ratio >= 1:
        raise ValueError('maintenance_margin_ratio must be less than one')
    # Cum is an accumulated deduction, not an extra fee.
    require_decimal(cumulative_maintenance_usdt, 'cumulative_maintenance_usdt')
    # Evaluate all multiplication/subtraction exactly before exposing Decimal money.
    result = exact_margin_offset(notional, maintenance_margin_ratio, cumulative_maintenance_usdt)
    # Do not hide invalid schedules by clamping a negative requirement to zero.
    if result < 0:
        raise ValueError('maintenance margin must not be negative')
    return fraction_to_decimal(result)


def find_tier(tiers: Sequence[Tier], notional: Decimal | Fraction) -> Tier:
    """Find a band in an ordered, contiguous [lower, upper) schedule.

    Fraction notionals permit exact lookup of repeating liquidation prices.
    The caller must provide an unbounded last band if extrapolation is wanted.
    """
    # Public notionals are Decimal; exact internal price products can be Fraction.
    if isinstance(notional, Decimal):
        require_decimal(notional, 'notional')
    elif not isinstance(notional, Fraction) or notional < 0:
        raise ValueError('notional must be a non-negative Decimal or Fraction')
    # Empty/gapped schedules must never silently select the highest risk tier.
    if not tiers:
        raise ValueError('maintenance tiers must not be empty')
    # Binary lookup uses exact comparisons and assigns boundaries to the upper band.
    low, high = 0, len(tiers)
    while low < high:
        middle = (low + high) // 2
        if notional < tiers[middle].notional_lower:
            high = middle
        else:
            low = middle + 1
    # The preceding floor is valid only while the cap has not been reached.
    if low and _contains_notional(tiers[low - 1], notional):
        return tiers[low - 1]
    raise ValueError('notional is outside the maintenance tiers')


def tiered_maintenance_margin(notional: Decimal, tiers: Sequence[MarginTier]) -> Decimal:
    """Select the current notional band and apply its accumulated deduction."""
    # Select by current marked notional, never by entry notional alone.
    tier = find_tier(tiers, notional)
    # Cum makes successive linear bands continuous at their shared boundary.
    return maintenance_margin(notional, tier.mm_rate, tier.maintenance_amount)
