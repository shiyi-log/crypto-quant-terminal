"""账户级风险门。返回不可变的决策，由执行层落实撤单、减仓及保护。"""

from decimal import Decimal

from packages.domain import (
    DAY_LOSS_LIMIT,
    DRAWDOWN_LIMIT,
    MAX_GROSS_EXPOSURE,
    MAX_ONE_SIDED_EXPOSURE,
    MAX_SIDE_EXPOSURE,
    MAX_SYMBOL_EXPOSURE,
    ZERO,
    Account,
    Portfolio,
    RiskDecision,
    RiskInputs,
)

# 顺序固定，便于重放同一快照时复核全部风险事件。
_CHECK_REASONS = (
    ("data_fresh", "data_stale"),
    ("data_complete", "data_incomplete"),
    ("ledger_reconciled", "ledger_unreconciled"),
    ("orders_reconciled", "orders_unreconciled"),
    ("balances_reconciled", "balances_unreconciled"),
    ("positions_reconciled", "positions_unreconciled"),
    ("protection_known", "protection_unknown"),
    ("market_connected", "market_disconnected"),
    ("exchange_connected", "exchange_disconnected"),
)


def _exposure_breaches(equity: Decimal, portfolio: Portfolio) -> list[str]:
    # 多个策略可能对同一合约提交多个目标，合并后检查，不能靠拆单绕过上限。
    by_symbol: dict[str, Decimal] = {}
    for target in portfolio.targets:
        symbol = target.symbol.upper()
        by_symbol[symbol] = by_symbol.get(symbol, ZERO) + target.notional

    reasons = []
    if any(value > equity * MAX_SYMBOL_EXPOSURE for value in by_symbol.values()):
        reasons.append("symbol_exposure_limit")
    long, short = portfolio.long_notional, portfolio.short_notional
    if long + short > equity * MAX_GROSS_EXPOSURE:
        reasons.append("gross_exposure_limit")
    if long and short:
        if max(long, short) > equity * MAX_SIDE_EXPOSURE:
            reasons.append("side_exposure_limit")
    elif long + short > equity * MAX_ONE_SIDED_EXPOSURE:
        reasons.append("one_sided_exposure_limit")
    return reasons


def evaluate_risk(
    account: Account,
    checks: RiskInputs,
    portfolio: Portfolio | None = None,
) -> RiskDecision:
    """按当前权益核对目标。任一检查未通过时仅允许减仓和平仓。"""
    equity = account.equity
    day_start = account.day_start_equity
    peak = account.peak_equity

    # 基准缺失时无法计算收益，显式标记不可用并禁止新增仓位。
    reasons = []
    daily_loss = drawdown = None
    if equity is None:
        reasons.append("account_equity_unknown")
    if day_start is None:
        reasons.append("day_start_equity_unknown")
    elif day_start <= ZERO:
        reasons.append("invalid_day_start_equity")
    elif equity is not None:
        daily_loss = max(ZERO, (day_start - equity) / day_start)
        if daily_loss >= DAY_LOSS_LIMIT:
            reasons.append("daily_loss_limit")
    if peak is None:
        reasons.append("peak_equity_unknown")
    elif peak <= ZERO:
        reasons.append("invalid_peak_equity")
    elif equity is not None:
        drawdown = max(ZERO, (peak - equity) / peak)
        if drawdown >= DRAWDOWN_LIMIT:
            reasons.append("drawdown_limit")

    reasons.extend(reason for field, reason in _CHECK_REASONS if getattr(checks, field) is not True)
    if portfolio is not None:
        if equity is not None:
            reasons.extend(_exposure_breaches(equity, portfolio))

    return RiskDecision(
        mode="reduce_only" if reasons else "normal",
        allow_increase=not reasons,
        reasons=tuple(reasons),
        daily_loss=daily_loss,
        drawdown=drawdown,
        cancel_opening_orders=bool(reasons),
        maintain_protection=True,
    )
