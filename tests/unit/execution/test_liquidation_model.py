"""测试强平模型"""
import pytest
from decimal import Decimal, Inexact, ROUND_DOWN, localcontext
from core.execution.liquidation_model import (
    LiquidationModel,
    Position,
    Candle,
    MaintenanceMarginTier,
)


class TestMaintenanceMarginTier:
    """测试维持保证金档位"""

    def test_get_tier_btc_tier1_low_notional(self):
        """BTC档位1：0-50k名义 → 0.4%维持保证金率，125x杠杆"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('10000'))

        assert tier.notional_lower == Decimal('0')
        assert tier.notional_upper == Decimal('50000')
        assert tier.mm_rate == Decimal('0.004')  # 0.4%
        assert tier.max_leverage == 125

    def test_get_tier_btc_tier2_medium_notional(self):
        """BTC档位2：50k-250k名义 → 0.5%维持保证金率，100x杠杆"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('100000'))

        assert tier.notional_lower == Decimal('50000')
        assert tier.notional_upper == Decimal('250000')
        assert tier.mm_rate == Decimal('0.005')  # 0.5%
        assert tier.max_leverage == 100

    def test_get_tier_btc_boundary_exact_50k(self):
        """BTC边界测试：恰好50k应落在第二档位"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('50000'))

        assert tier.mm_rate == Decimal('0.005')  # 第二档
        assert tier.max_leverage == 100

    def test_get_tier_btc_tier3_high_notional(self):
        """BTC档位3：250k-1M名义 → 1.0%维持保证金率，50x杠杆"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('500000'))

        assert tier.mm_rate == Decimal('0.01')  # 1.0%
        assert tier.max_leverage == 50

    def test_get_tier_btc_very_high_notional(self):
        """BTC极高名义：10M+ → 2.5%+维持保证金率"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('5000000'))

        assert tier.mm_rate == Decimal('0.025')  # 2.5%
        assert tier.max_leverage == 20

    def test_get_tier_eth_tier1(self):
        """ETH档位1：0-10k名义 → 0.5%维持保证金率，100x杠杆"""
        tier = MaintenanceMarginTier.get_tier('ETHUSDT', Decimal('5000'))

        assert tier.mm_rate == Decimal('0.005')  # 0.5%
        assert tier.max_leverage == 100

    def test_get_tier_eth_tier2(self):
        """ETH档位2：10k-100k名义 → 0.65%维持保证金率，75x杠杆"""
        tier = MaintenanceMarginTier.get_tier('ETHUSDT', Decimal('50000'))

        assert tier.mm_rate == Decimal('0.0065')  # 0.65%
        assert tier.max_leverage == 75

    def test_get_tier_trx_tier1(self):
        """TRX档位1：0-5k名义 → 0.65%维持保证金率，75x杠杆"""
        tier = MaintenanceMarginTier.get_tier('TRXUSDT', Decimal('2000'))

        assert tier.mm_rate == Decimal('0.0065')  # 0.65%
        assert tier.max_leverage == 75

    def test_get_tier_symbol_with_suffix(self):
        """支持带交易对后缀的symbol格式"""
        tier1 = MaintenanceMarginTier.get_tier('BTC/USDT:USDT', Decimal('10000'))
        tier2 = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('10000'))

        assert tier1.mm_rate == tier2.mm_rate
        assert tier1.max_leverage == tier2.max_leverage

    def test_get_tier_unknown_symbol(self):
        """未知交易对：应返回保守默认档位"""
        tier = MaintenanceMarginTier.get_tier('UNKNOWN', Decimal('10000'))

        assert tier.mm_rate == Decimal('0.05')  # 5.0% 保守
        assert tier.max_leverage == 10

    def test_get_tier_超出最高档位(self):
        """名义超出档位表最高值：应使用最后一档"""
        tier = MaintenanceMarginTier.get_tier('BTCUSDT', Decimal('1000000000'))  # 1B

        # 应使用最后一档的维持保证金率
        assert tier.mm_rate == Decimal('0.50')  # 50%
        assert tier.max_leverage == 1


class TestLiquidationModel:
    """测试强平模型核心逻辑"""

    @pytest.fixture
    def model(self):
        return LiquidationModel()

    def test_long_position_liquidation_by_mark_price(self, model):
        """长仓通过标记价触发强平"""
        position = Position(
            symbol='BTCUSDT',
            side='long',
            entry_price=Decimal('50000'),
            qty=Decimal('0.1'),  # 5000 USDT名义
            entry_notional=Decimal('5000'),
            opened_timestamp=1000000,
            leverage=Decimal('100'),
        )

        # Equity 50 + 0.1 × (p - 50,000) meets maintenance 0.004 × 0.1 × p.
        # The exact root is 49,500 / 0.996, reported to 80 significant digits.
        bar = Candle(
            timestamp=1001000,
            mark_open=Decimal('50100'),
            mark_high=Decimal('50100'),
            mark_low=Decimal('49698.7'),  # first BTC tick below the root
            mark_close=Decimal('49700'),
            trade_open=Decimal('50100'),
            trade_high=Decimal('50100'),
            trade_low=Decimal('49698.8'),  # first BTC tick above the root
            trade_close=Decimal('50000'),
        )

        check = model.check_position(position, bar, maintenance_margin_rate=Decimal('0.004'))

        assert check.is_liquidated_by_mark is True
        assert check.is_liquidated_by_trade is False
        assert check.liquidation_price == Decimal(
            '49698.795180722891566265060240963855421686746987951807228915662650602409638554217'
        )
        assert check.bankruptcy_price == Decimal('49500')
        assert check.liquidation_fill_price == Decimal('49499.9')
        assert check.realized_loss == Decimal('50.01')

    def test_short_position_liquidation_by_trade_price(self, model):
        """空仓通过交易价触发强平"""
        position = Position(
            symbol='ETHUSDT',
            side='short',
            entry_price=Decimal('3000'),
            qty=Decimal('-1'),  # 3000 USDT名义
            entry_notional=Decimal('3000'),
            opened_timestamp=1000000,
            leverage=Decimal('100'),
        )

        # Equity 30 + (3,000 - p) meets maintenance 0.004 × p.
        # The exact root is 3,030 / 1.004.
        bar = Candle(
            timestamp=1001000,
            mark_open=Decimal('2990'),
            mark_high=Decimal('3017.92'),  # first ETH tick below the root
            mark_low=Decimal('2980'),
            mark_close=Decimal('3000'),
            trade_open=Decimal('2995'),
            trade_high=Decimal('3017.93'),  # first ETH tick above the root
            trade_low=Decimal('2985'),
            trade_close=Decimal('3010'),
        )

        check = model.check_position(position, bar, maintenance_margin_rate=Decimal('0.004'))

        assert check.is_liquidated_by_mark is False
        assert check.is_liquidated_by_trade is True
        assert check.liquidation_price == Decimal(
            '3017.9282868525896414342629482071713147410358565737051792828685258964143426294821'
        )
        assert check.bankruptcy_price == Decimal('3030')
        assert check.liquidation_fill_price == Decimal('3030.01')
        assert check.realized_loss == Decimal('30.01')

    @pytest.mark.parametrize(('emax', 'trap_inexact'), [(99, False), (99, True), (2, False)])
    def test_repeating_liquidation_price_ignores_caller_decimal_context(
        self, model, emax, trap_inexact,
    ):
        position = Position(
            symbol='BTCUSDT', side='long', entry_price=Decimal('50000'), qty=Decimal('0.1'),
            entry_notional=Decimal('5000'), opened_timestamp=1000000, leverage=Decimal('100'),
        )
        bar = Candle(
            timestamp=1001000,
            mark_open=Decimal('50000'), mark_high=Decimal('50000'),
            mark_low=Decimal('49698.7'), mark_close=Decimal('50000'),
            trade_open=Decimal('50000'), trade_high=Decimal('50000'),
            trade_low=Decimal('49698.8'), trade_close=Decimal('50000'),
        )

        with localcontext(prec=3, rounding=ROUND_DOWN, Emax=emax) as context:
            context.traps[Inexact] = trap_inexact
            check = model.check_position(position, bar, maintenance_margin_rate=Decimal('0.004'))

        assert check.liquidation_price == Decimal(
            '49698.795180722891566265060240963855421686746987951807228915662650602409638554217'
        )
        assert check.is_liquidated_by_mark is True
        assert check.is_liquidated_by_trade is False

    @pytest.mark.parametrize(('entry', 'root', 'rate', 'cum'), [
        ('1089', '990', '0.01', '0'),
        ('1100', '1000', '0.02', '10'),
    ])
    def test_uses_liquidation_notional_and_selects_upper_band_at_exact_floor(
        self, model, entry, root, rate, cum,
    ):
        # Both positions enter above the floor. For the first, bankruptcy is
        # 980.1 and maintenance equals equity at 990. For the second, maintenance
        # equals equity at 1,000, which belongs to the upper band.
        entry_price = Decimal(entry)
        liquidation_price = Decimal(root)
        tiers = (
            MaintenanceMarginTier(Decimal('0'), Decimal('1000'), Decimal('0.01'), 10),
            MaintenanceMarginTier(Decimal('1000'), Decimal('2000'), Decimal('0.02'), 10, Decimal('10')),
        )
        position = Position(
            symbol='ETHUSDT', side='long', entry_price=entry_price, qty=Decimal('1'),
            entry_notional=entry_price, opened_timestamp=1000000, leverage=Decimal('10'),
        )
        bar = Candle(
            timestamp=1001000,
            mark_open=entry_price, mark_high=entry_price,
            mark_low=liquidation_price, mark_close=entry_price,
            trade_open=entry_price, trade_high=entry_price,
            trade_low=liquidation_price + Decimal('0.01'), trade_close=entry_price,
        )

        check = model.check_position(position, bar, tiers=tiers)

        assert check.liquidation_price == liquidation_price
        assert check.maintenance_margin_rate == Decimal(rate)
        assert check.maintenance_amount == Decimal(cum)
        assert check.is_liquidated_by_mark is True
        assert check.is_liquidated_by_trade is False

    def test_no_liquidation_within_maintenance_margin(self, model):
        """在维持保证金范围内不触发强平"""
        position = Position(
            symbol='BTCUSDT',
            side='long',
            entry_price=Decimal('50000'),
            qty=Decimal('0.1'),
            entry_notional=Decimal('5000'),
            opened_timestamp=1000000,
            leverage=Decimal('100'),
        )

        # Neither path crosses the exact liquidation threshold (~49,698.80).
        bar = Candle(
            timestamp=1001000,
            mark_open=Decimal('50000'),
            mark_high=Decimal('50200'),
            mark_low=Decimal('49900'),
            mark_close=Decimal('50100'),
            trade_open=Decimal('50000'),
            trade_high=Decimal('50200'),
            trade_low=Decimal('49900'),
            trade_close=Decimal('50100'),
        )

        check = model.check_position(position, bar, maintenance_margin_rate=Decimal('0.004'))

        assert check.is_liquidated_by_mark is False
        assert check.is_liquidated_by_trade is False
        assert not check  # __bool__ should return False

    def test_stress_slippage_scenarios(self, model):
        """压力滑点场景"""
        base_price = Decimal('50000')

        # 基准滑点（1 tick）
        slipped_base_long = model.apply_stress_slippage(base_price, 'long', 'base')
        assert slipped_base_long == Decimal('49999.99')  # -0.01

        slipped_base_short = model.apply_stress_slippage(base_price, 'short', 'base')
        assert slipped_base_short == Decimal('50000.01')  # +0.01

        # 压力滑点（5 tick）
        slipped_stress_long = model.apply_stress_slippage(base_price, 'long', 'stress')
        assert slipped_stress_long == Decimal('49999.95')  # -0.05

        slipped_stress_short = model.apply_stress_slippage(base_price, 'short', 'stress')
        assert slipped_stress_short == Decimal('50000.05')  # +0.05
