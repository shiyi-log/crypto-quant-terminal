"""
Binance USDT-M 强平模型

职责：
1. 计算维持保证金档位
2. 逐K线检查强平触发（标记价vs交易价双路径）
3. 模拟强平成交价（破产价+滑点）
4. 记录强平事件

参考：
- https://www.binance.com/en/support/faq/detail/360033525271
- https://www.binance.com/en/support/faq/b3c689c1f50a44cabb3a84e663b81d93
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Optional

from .symbols import normalize_symbol
from .tier_math import (
    find_tier,
    fraction_to_decimal,
    maintenance_margin,
    require_decimal,
)


# Binance USDT-M 维持保证金档位表
# 来源：https://www.binance.com/en/futures/trading-parameters/perpetual/leverage-margin
# 更新：2024-10-22
# 注意：实际档位会定期调整，生产环境应从API动态获取

BINANCE_USDT_M_TIERS = {
    'BTCUSDT': [
        # (名义下限, 名义上限, 维持保证金率, 最大杠杆)
        (Decimal('0'), Decimal('50000'), Decimal('0.004'), 125),      # 0-50k: 0.4%, 125x
        (Decimal('50000'), Decimal('250000'), Decimal('0.005'), 100),  # 50k-250k: 0.5%, 100x
        (Decimal('250000'), Decimal('1000000'), Decimal('0.01'), 50),  # 250k-1M: 1.0%, 50x
        (Decimal('1000000'), Decimal('10000000'), Decimal('0.025'), 20), # 1M-10M: 2.5%, 20x
        (Decimal('10000000'), Decimal('20000000'), Decimal('0.05'), 10), # 10M-20M: 5.0%, 10x
        (Decimal('20000000'), Decimal('50000000'), Decimal('0.10'), 5),  # 20M-50M: 10.0%, 5x
        (Decimal('50000000'), Decimal('100000000'), Decimal('0.125'), 4), # 50M-100M: 12.5%, 4x
        (Decimal('100000000'), Decimal('200000000'), Decimal('0.15'), 3), # 100M-200M: 15.0%, 3x
        (Decimal('200000000'), Decimal('300000000'), Decimal('0.25'), 2), # 200M-300M: 25.0%, 2x
        (Decimal('300000000'), Decimal('500000000'), Decimal('0.50'), 1), # 300M-500M: 50.0%, 1x
    ],
    'ETHUSDT': [
        (Decimal('0'), Decimal('10000'), Decimal('0.005'), 100),
        (Decimal('10000'), Decimal('100000'), Decimal('0.0065'), 75),
        (Decimal('100000'), Decimal('500000'), Decimal('0.01'), 50),
        (Decimal('500000'), Decimal('1000000'), Decimal('0.025'), 20),
        (Decimal('1000000'), Decimal('2000000'), Decimal('0.05'), 10),
        (Decimal('2000000'), Decimal('5000000'), Decimal('0.10'), 5),
        (Decimal('5000000'), Decimal('10000000'), Decimal('0.125'), 4),
        (Decimal('10000000'), Decimal('20000000'), Decimal('0.15'), 3),
        (Decimal('20000000'), Decimal('50000000'), Decimal('0.25'), 2),
        (Decimal('50000000'), Decimal('100000000'), Decimal('0.50'), 1),
    ],
    'TRXUSDT': [
        (Decimal('0'), Decimal('5000'), Decimal('0.0065'), 75),
        (Decimal('5000'), Decimal('25000'), Decimal('0.01'), 50),
        (Decimal('25000'), Decimal('100000'), Decimal('0.02'), 25),
        (Decimal('100000'), Decimal('250000'), Decimal('0.05'), 10),
        (Decimal('250000'), Decimal('1000000'), Decimal('0.10'), 5),
        (Decimal('1000000'), Decimal('2000000'), Decimal('0.125'), 4),
        (Decimal('2000000'), Decimal('5000000'), Decimal('0.15'), 3),
        (Decimal('5000000'), Decimal('10000000'), Decimal('0.25'), 2),
        (Decimal('10000000'), Decimal('30000000'), Decimal('0.50'), 1),
    ],
}


@dataclass
class MaintenanceMarginTier:
    """Binance USDT-M 维持保证金档位"""

    notional_lower: Decimal  # 名义下限（USDT）
    notional_upper: Decimal  # 名义上限（USDT）
    mm_rate: Decimal         # 维持保证金率（小数）
    max_leverage: int        # 最大杠杆倍数

    # Binance cum: subtract this accumulated amount from notional * mm_rate.
    maintenance_amount: Decimal = Decimal('0')

    @classmethod
    def get_tiers(cls, symbol: str) -> tuple[MaintenanceMarginTier, ...]:
        """Build the dated research schedule, with continuous maintenance amounts.

        These static bands are not current account API evidence. Execution users
        must supply a verified schedule; the legacy unknown-symbol fallback is
        retained only as a conservative research assumption.
        """
        # Reuse the project normalizer so compact and CCXT names select one market.
        try:
            normalized = normalize_symbol(symbol).replace('/USDT:USDT', 'USDT')
        except ValueError:
            # Preserve legacy bare unknown symbols without accepting malformed market paths.
            if not isinstance(symbol, str) or not symbol.isascii() or not symbol.isalnum():
                raise
            normalized = symbol.upper()
        # Unknown valid USDT markets retain the existing 5 percent research fallback.
        rows = BINANCE_USDT_M_TIERS.get(normalized)
        if rows is None:
            return (cls(Decimal('0'), Decimal('Infinity'), Decimal('0.05'), 10),)
        # cum_i = cum_(i-1) + floor_i * (rate_i - rate_(i-1)).
        cumulative = Fraction(0)
        previous_rate = Fraction(0)
        result = []
        for index, (lower, upper, rate, max_leverage) in enumerate(rows):
            # Use rational intermediates so global Decimal precision cannot break continuity.
            cumulative += Fraction(lower) * (Fraction(rate) - previous_rate)
            # Preserve the existing research behavior above the last published cap.
            cap = Decimal('Infinity') if index == len(rows) - 1 else upper
            result.append(cls(lower, cap, rate, max_leverage, fraction_to_decimal(cumulative)))
            previous_rate = Fraction(rate)
        return tuple(result)

    @classmethod
    def get_tier(cls, symbol: str, notional: Decimal) -> MaintenanceMarginTier:
        """Look up current notional in half-open bands; an exact floor starts a band."""
        # Invalid negative, float or non-finite notional must not select the last band.
        require_decimal(notional, 'notional')
        # Binary search shares the same boundary convention as liquidation calculations.
        return find_tier(cls.get_tiers(symbol), notional)

    def calculate_maintenance_margin(self, notional: Decimal) -> Decimal:
        """Return notional * mm_rate - cum for this band's linear segment."""
        # Callers selecting a band explicitly can also evaluate its boundary value.
        return maintenance_margin(notional, self.mm_rate, self.maintenance_amount)


@dataclass
class Position:
    """持仓信息（供测试和回测使用）"""

    symbol: str
    side: str  # 'long' 或 'short'
    entry_price: Decimal
    qty: Decimal  # 正数=多头，负数=空头
    entry_notional: Decimal
    opened_timestamp: int
    leverage: Decimal = Decimal('100')


@dataclass
class Candle:
    """K线数据（包含标记价和交易价）"""

    timestamp: int

    # 标记价OHLC（用于浮盈计算和强平触发检查）
    mark_open: Decimal
    mark_high: Decimal
    mark_low: Decimal
    mark_close: Decimal

    # 交易价OHLC（用于实际成交价）
    trade_open: Decimal
    trade_high: Decimal
    trade_low: Decimal
    trade_close: Decimal

    volume: Optional[Decimal] = None


@dataclass
class LiquidationCheckpoint:
    """强平检查点（单根K线的结果）"""

    timestamp: int
    symbol: str
    side: str

    # 持仓信息
    entry_price: Decimal
    entry_notional: Decimal
    qty: Decimal

    # K线价格
    mark_price: Decimal  # 标记价（收盘）
    trade_price_high: Decimal  # 交易价高点
    trade_price_low: Decimal   # 交易价低点

    # 触发标志
    is_liquidated_by_mark: bool  # 标记价触发
    is_liquidated_by_trade: bool  # 交易价触发

    # 价格
    liquidation_price: Optional[Decimal] = None  # 理论强平价
    liquidation_fill_price: Optional[Decimal] = None  # 实际成交价（含滑点）

    # 损失
    realized_loss: Optional[Decimal] = None  # 已实现损失（USDT）

    # Audit fields describe the assumptions used for this particular checkpoint.
    bankruptcy_price: Optional[Decimal] = None
    maintenance_margin_rate: Optional[Decimal] = None
    maintenance_amount: Optional[Decimal] = None
    initial_margin: Optional[Decimal] = None
    slippage_scenario: str = 'base'
    tick_size: Optional[Decimal] = None

    def __bool__(self) -> bool:
        """是否触发强平"""
        return self.is_liquidated_by_mark or self.is_liquidated_by_trade


class LiquidationModel:
    """Isolated linear USDT-M research model with independent OHLC trigger paths.

    Mark price is the exchange liquidation trigger. Trade price is a separate
    stress counterfactual; both flags remain available in the checkpoint. Fees,
    funding and cross-margin collateral are outside this isolated-margin model.
    """

    # Dated research defaults; pass exchange PRICE_FILTER.tickSize when available.
    TICK_SIZES = {
        'BTCUSDT': Decimal('0.1'),
        'ETHUSDT': Decimal('0.01'),
        'TRXUSDT': Decimal('0.00001'),
    }

    def check_position(
        self,
        position: Position,
        bar: Candle,
        maintenance_margin_rate: Decimal | None = None,
        *,
        scenario: str = 'base',
        tick_size: Decimal | None = None,
        tiers: tuple[MaintenanceMarginTier, ...] | None = None,
    ) -> LiquidationCheckpoint:
        """Return trigger flags, bankruptcy-based fill, loss and calculation inputs.

        Omit maintenance_margin_rate to use tiered maintenance at liquidation
        notional. Supplying a rate explicitly requests a flat-rate model with
        cum=0 (legacy stress inputs); it does not substitute for a tier snapshot.
        An explicit tiers tuple supplies an account-specific schedule instead.
        """
        # Only the two supported directions can determine adverse price movement.
        if position.side not in ('long', 'short'):
            raise ValueError('side must be long or short')
        # All monetary inputs must already be Decimal; never ingest a binary float.
        require_decimal(position.entry_price, 'entry_price', positive=True)
        require_decimal(position.entry_notional, 'entry_notional', positive=True)
        require_decimal(position.leverage, 'leverage', positive=True)
        if not isinstance(position.qty, Decimal) or not position.qty.is_finite() or not position.qty:
            raise ValueError('qty must be a finite non-zero Decimal')
        # Side is authoritative; both signed and unsigned quantity conventions work.
        quantity = abs(Fraction(position.qty))
        entry = Fraction(position.entry_price)
        # Reject inconsistent collateral assumptions rather than inventing leverage.
        if entry * quantity != Fraction(position.entry_notional):
            raise ValueError('entry_notional must equal entry_price * abs(qty)')
        # OHLC extremes represent positive linear-contract prices on each path.
        for field in ('mark_open', 'mark_high', 'mark_low', 'mark_close',
                      'trade_open', 'trade_high', 'trade_low', 'trade_close'):
            require_decimal(getattr(bar, field), field, positive=True)
        for prefix in ('mark', 'trade'):
            # A malformed candle must not silently hide a crossing in either path.
            if not (getattr(bar, prefix + '_low') <= getattr(bar, prefix + '_open')
                    <= getattr(bar, prefix + '_high')
                    and getattr(bar, prefix + '_low') <= getattr(bar, prefix + '_close')
                    <= getattr(bar, prefix + '_high')):
                raise ValueError(f'{prefix} OHLC bounds are inconsistent')
        # Resolve and validate simulation assumptions even on a non-liquidating bar.
        resolved_tick = self._tick_size(position.symbol, tick_size)
        if scenario not in ('base', 'stress'):
            raise ValueError('scenario must be base or stress')
        # An explicit rate and a schedule have incompatible cum semantics.
        if maintenance_margin_rate is not None and tiers is not None:
            raise ValueError('supply maintenance_margin_rate or tiers, not both')
        if maintenance_margin_rate is not None:
            # The explicit legacy rate is a flat schedule, independent of symbol bands.
            require_decimal(maintenance_margin_rate, 'maintenance_margin_rate')
            if maintenance_margin_rate >= 1:
                raise ValueError('maintenance_margin_rate must be less than one')
            schedule = (MaintenanceMarginTier(Decimal('0'), Decimal('Infinity'),
                                              maintenance_margin_rate, 1),)
        else:
            # Verified callers may inject account bands; otherwise use research defaults.
            schedule = tiers if tiers is not None else MaintenanceMarginTier.get_tiers(position.symbol)
        # Validate continuous, ordered bands before solving across tier transitions.
        self._validate_tiers(schedule)
        direction = Fraction(1 if position.side == 'long' else -1)
        # Isolated initial collateral is entry notional / actual leverage.
        margin = Fraction(position.entry_notional) / Fraction(position.leverage)
        # Bankruptcy is zero equity: margin + direction * qty * (price - entry) = 0.
        bankruptcy = entry - direction * margin / quantity
        # Liquidation is equity = price * qty * mmr - cum, not bankruptcy itself.
        liquidation = None
        selected = None
        for tier in schedule:
            rate = Fraction(tier.mm_rate)
            cumulative = Fraction(tier.maintenance_amount)
            # Solve each linear band exactly, then test its candidate notional membership.
            candidate = (direction * quantity * entry - margin - cumulative) / (
                quantity * (direction - rate))
            if candidate >= 0:
                notional = candidate * quantity
                if tier.notional_lower <= notional < tier.notional_upper:
                    liquidation, selected = candidate, tier
                    break
        # A fully collateralized long can have no positive liquidation price.
        if liquidation is None:
            if position.side == 'long' and margin >= entry * quantity:
                liquidation, selected = Fraction(0), schedule[0]
            else:
                raise ValueError('no liquidation price is covered by the maintenance tiers')
        # Compare exact rational values: a repeating displayed price is never rounded first.
        mark_extreme = bar.mark_low if position.side == 'long' else bar.mark_high
        trade_extreme = bar.trade_low if position.side == 'long' else bar.trade_high
        if position.side == 'long':
            by_mark = Fraction(mark_extreme) <= liquidation
            by_trade = Fraction(trade_extreme) <= liquidation
        else:
            by_mark = Fraction(mark_extreme) >= liquidation
            by_trade = Fraction(trade_extreme) >= liquidation
        fill = loss = None
        if by_mark or by_trade:
            # Both trigger paths must produce a complete, identically defined fill event.
            fill = self._slipped_price(bankruptcy, position.side, scenario, resolved_tick)
            # Realized loss includes adverse slippage beyond posted margin; do not cap it.
            loss = fraction_to_decimal(direction * quantity * (entry - Fraction(fill)))
        # Checkpoints retain source prices and all assumptions for deterministic replay.
        return LiquidationCheckpoint(
            timestamp=bar.timestamp, symbol=position.symbol, side=position.side,
            entry_price=position.entry_price, entry_notional=position.entry_notional,
            qty=position.qty, mark_price=bar.mark_close,
            trade_price_high=bar.trade_high, trade_price_low=bar.trade_low,
            is_liquidated_by_mark=by_mark, is_liquidated_by_trade=by_trade,
            liquidation_price=fraction_to_decimal(liquidation),
            liquidation_fill_price=fill, realized_loss=loss,
            bankruptcy_price=fraction_to_decimal(bankruptcy),
            maintenance_margin_rate=selected.mm_rate,
            maintenance_amount=selected.maintenance_amount,
            initial_margin=fraction_to_decimal(margin), slippage_scenario=scenario,
            tick_size=resolved_tick,
        )

    @staticmethod
    def _validate_tiers(tiers: tuple[MaintenanceMarginTier, ...]) -> None:
        """Reject gaps, decreasing rates and discontinuous maintenance requirements."""
        if not tiers:
            raise ValueError('maintenance tiers must not be empty')
        previous = None
        for tier in tiers:
            # Floors, rates and cum are finite Decimals; only the last cap may be infinity.
            require_decimal(tier.notional_lower, 'notional_lower')
            require_decimal(tier.mm_rate, 'mm_rate')
            require_decimal(tier.maintenance_amount, 'maintenance_amount')
            if (not isinstance(tier.notional_upper, Decimal) or tier.notional_upper.is_nan()
                    or tier.notional_upper <= tier.notional_lower or tier.mm_rate >= 1):
                raise ValueError('invalid maintenance band')
            if previous is None:
                # Zero notional must require zero maintenance collateral.
                if tier.notional_lower != 0 or tier.maintenance_amount != 0:
                    raise ValueError('first maintenance band must start at zero with zero cum')
            else:
                # Adjacent rates cannot decrease, and their floors/caps must touch.
                if previous.notional_upper != tier.notional_lower or previous.mm_rate > tier.mm_rate:
                    raise ValueError('maintenance tiers must be contiguous and nondecreasing')
                # Continuity prevents artificial jumps in equity requirements at a floor.
                expected = (Fraction(previous.maintenance_amount) + Fraction(tier.notional_lower)
                            * (Fraction(tier.mm_rate) - Fraction(previous.mm_rate)))
                if Fraction(tier.maintenance_amount) != expected:
                    raise ValueError('maintenance tiers have discontinuous cumulative amounts')
            previous = tier

    @classmethod
    def _tick_size(cls, symbol: str | None, tick_size: Decimal | None) -> Decimal:
        """Prefer explicit exchange tick metadata; keep the legacy standalone default."""
        # A caller-supplied PRICE_FILTER tick always supersedes the dated defaults.
        if tick_size is not None:
            require_decimal(tick_size, 'tick_size', positive=True)
            return tick_size
        # Old standalone stress calls had no symbol and used one cent.
        if symbol is None:
            return Decimal('0.01')
        # Different markets must not inherit BTC/ETH's price increment silently.
        normalized = normalize_symbol(symbol).replace('/USDT:USDT', 'USDT')
        if normalized not in cls.TICK_SIZES:
            raise ValueError('unknown tick size; supply exchange tick_size explicitly')
        return cls.TICK_SIZES[normalized]

    def apply_stress_slippage(
        self,
        base_price: Decimal,
        side: str,
        scenario: str = 'base',
        *,
        tick_size: Decimal | None = None,
        symbol: str | None = None,
    ) -> Decimal:
        """Apply one/five adverse ticks to bankruptcy price, then round adversely.

        Long liquidation sells: round down. Short liquidation buys: round up.
        A sell fill has a zero price floor in this bounded stress simulation.
        """
        # A bankrupt long can reach zero but a contract price cannot be negative.
        require_decimal(base_price, 'base_price')
        if side not in ('long', 'short'):
            raise ValueError('side must be long or short')
        # Reject misspelled stress modes instead of silently using the base scenario.
        if scenario not in ('base', 'stress'):
            raise ValueError('scenario must be base or stress')
        # Keep the standalone public interface Decimal-only.
        resolved_tick = self._tick_size(symbol, tick_size)
        return self._slipped_price(Fraction(base_price), side, scenario, resolved_tick)

    @staticmethod
    def _slipped_price(
        base_price: Fraction, side: str, scenario: str, tick_size: Decimal,
    ) -> Decimal:
        """Round the exact bankruptcy ratio only after applying adverse ticks."""
        # Liquidation calculations may have repeating ratios smaller than any display precision.
        tick = Fraction(tick_size)
        ticks = 1 if scenario == 'base' else 5
        # Perform adverse shifting and price-grid rounding with exact integer arithmetic.
        shifted = base_price / tick + (-ticks if side == 'long' else ticks)
        if side == 'long':
            # A linear contract cannot sell for a negative price.
            units = max(0, shifted.numerator // shifted.denominator)
        else:
            # Ceiling to the next grid point preserves adverse short buyback slippage.
            units = -(-shifted.numerator // shifted.denominator)
        # Tick-aligned Decimal fills allow exact loss accounting without float conversion.
        return fraction_to_decimal(units * tick)
