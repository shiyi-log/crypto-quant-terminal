"""只读核对 Demo 快照、持仓、保护单和本地工作流。没有交易或账本写入入口。"""

from collections import Counter
from decimal import Decimal
from typing import Any

from apps.execution.recovery import MAX_EVIDENCE_AGE_MS, replay_positions
from packages.exchange.binance_account import (
    BinanceAccountSnapshot,
    BinanceOrder,
    BinancePosition,
)
from packages.execution import OrderStatus, OrderWorkflow
from packages.reconciliation import (
    BalanceSnapshot,
    OrderSnapshot,
    PositionSnapshot,
    reconcile_balances,
    reconcile_orders,
    reconcile_positions,
)

_ZERO = Decimal(0)
_OPEN = {OrderStatus.LIMIT_OPEN, OrderStatus.LIMIT_PARTIALLY_FILLED, OrderStatus.FALLBACK_OPEN}
_PENDING = {
    OrderStatus.LIMIT_SUBMITTING,
    OrderStatus.FALLBACK_SUBMITTING,
    OrderStatus.CANCEL_REQUESTED,
    OrderStatus.QUARANTINED,
}


def _stop_quantity(
    position: BinancePosition,
    order: BinanceOrder,
    *,
    algo: bool,
    now_ms: int,
) -> Decimal | None:
    """只认有效的止损市价委托。止盈、未激活跟踪单和普通限价单不能替代止损。"""
    long = position.position_amount > 0
    if (
        order.symbol != position.symbol
        or order.side != ("SELL" if long else "BUY")
        or order.order_type != "STOP_MARKET"
        or order.status not in ({"NEW"} if algo else {"NEW", "PARTIALLY_FILLED"})
        or (order.good_till_ms and order.good_till_ms <= now_ms)
    ):
        return _ZERO
    if order.position_side not in ("LONG", "SHORT", "BOTH"):
        return None
    if position.position_side != order.position_side:
        return _ZERO
    if order.stop_price is None or order.stop_price <= 0:
        return None
    if order.close_position is True:
        return abs(position.position_amount)
    if order.position_side == "BOTH" and order.reduce_only is not True:
        return _ZERO if order.reduce_only is False else None
    if order.orig_qty <= 0 or not _ZERO <= order.executed_qty <= order.orig_qty:
        return None
    return order.orig_qty - order.executed_qty


def _protection(snapshot: BinanceAccountSnapshot, *, now_ms: int, verified: bool) -> dict[str, Any]:
    algo = snapshot.algo_orders
    result = {
        "status": "unknown",
        "items": [],
        "regular_count": len(snapshot.open_orders),
        "algo_count": len(algo) if algo is not None else None,
    }
    if not verified or algo is None:
        return result
    candidates = [(order, False) for order in snapshot.open_orders] + [
        (order, True) for order in algo
    ]
    # 重复记录和跨接口重复的客户单号不能累加为完整覆盖。
    ids = Counter((o.symbol, o.client_order_id) for o, _ in candidates)
    venue_ids = Counter((o.symbol, o.order_id, alg) for o, alg in candidates)
    for position in snapshot.positions:
        if not position.position_amount:
            continue
        required = abs(position.position_amount)
        covered = _ZERO
        uncertain = False
        for order, is_algo in candidates:
            qty = _stop_quantity(position, order, algo=is_algo, now_ms=now_ms)
            if qty == 0:
                continue
            if (
                qty is None
                or ids[order.symbol, order.client_order_id] != 1
                or venue_ids[order.symbol, order.order_id, is_algo] != 1
            ):
                uncertain = True
                continue
            covered += qty
        state = (
            "unknown"
            if uncertain or covered > required
            else "covered"
            if covered == required
            else "partial"
            if covered
            else "missing"
        )
        result["items"].append(
            {
                "symbol": position.symbol,
                "side": "long" if position.position_amount > 0 else "short",
                "required_quantity": required,
                "covered_quantity": covered,
                "status": state,
            }
        )
    states = {row["status"] for row in result["items"]}
    if not states:
        result["status"] = "not_applicable"
    elif "unknown" not in states:
        result["status"] = next(iter(states)) if len(states) == 1 else "partial"
    return result


def _positions(rows: tuple[BinancePosition, ...], observed: int) -> list[PositionSnapshot]:
    return [
        PositionSnapshot(
            p.symbol,
            "long" if p.position_amount > 0 else "short",
            abs(p.position_amount),
            p.entry_price,
            observed,
        )
        for p in rows
        if p.position_amount
    ]


def _position_modes(rows: tuple[BinancePosition, ...]) -> dict[tuple[str, str], str] | None:
    result = {}
    for p in rows:
        if not p.position_amount:
            continue
        side = "LONG" if p.position_amount > 0 else "SHORT"
        if p.position_side not in (side, "BOTH") or (p.symbol, side) in result:
            return None
        # 同一合约的正负两条非零持仓必须分别为 LONG 和 SHORT，单向模式不能同时持有两侧。
        opposite = "SHORT" if side == "LONG" else "LONG"
        other = result.get((p.symbol, opposite))
        if other is not None and (other == "BOTH" or p.position_side == "BOTH"):
            return None
        result[p.symbol, side] = p.position_side
    return result


def _workflow_orders(workflows: tuple[OrderWorkflow, ...]) -> list[OrderSnapshot] | None:
    rows = []
    for work in workflows:
        if work.status in _PENDING:
            return None
        if work.status not in _OPEN:
            continue
        fallback = work.status is OrderStatus.FALLBACK_OPEN
        intent = work.fallback if fallback else work.intent
        if not intent or work.last_observed_at_ms is None:
            return None
        executed = work.fallback_executed_quantity if fallback else work.executed_quantity
        rows.append(
            OrderSnapshot(
                intent.client_order_id,
                intent.symbol,
                intent.side,
                intent.quantity,
                executed,
                "PARTIALLY_FILLED" if executed else "NEW",
                work.last_observed_at_ms,
                None if fallback else work.venue_order_id,
            )
        )
    return rows


def _workflow_positions(
    workflows: tuple[OrderWorkflow, ...], now_ms: int
) -> list[PositionSnapshot] | None:
    seen = set()
    for work in workflows:
        if work.status in _PENDING:
            return None
        if (
            sum(fill.quantity for fill in work.fills)
            != work.executed_quantity + work.fallback_executed_quantity
        ):
            return None
        for fill in work.fills:
            key = (work.intent.symbol, fill.fill_id)
            if key in seen or fill.occurred_at_ms > now_ms:
                return None
            seen.add(key)
    expected = replay_positions(workflows)
    if expected is None:
        return None
    return [
        PositionSnapshot(symbol, "long" if qty > 0 else "short", abs(qty), entry, now_ms)
        for symbol, (qty, entry) in expected.items()
    ]


def reconcile_demo(
    snapshot: BinanceAccountSnapshot,
    workflows: tuple[OrderWorkflow, ...] | None,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """区分接口交叉核对与独立本地凭证。没有完整账本时永不授予交易许可。"""
    observed = snapshot.fetched_at_ms
    fresh = 0 <= now_ms - observed <= MAX_EVIDENCE_AGE_MS
    issues = ["ledger_baseline_missing", "fill_history_scope_limited"]
    rows = []
    if not fresh:
        issues.append("account_snapshot_stale")
    if snapshot.fills_truncated or snapshot.income_truncated:
        issues.append("account_history_truncated")
    if snapshot.algo_orders is None:
        issues.append("algo_orders_unavailable")
    if workflows is None:
        issues.append("workflow_store_unavailable")

    def compare(name, left, right, check, *, missing, differences=()):
        codes = list(differences)
        if not fresh or left is None or right is None:
            state = "unknown"
            codes.append(missing if fresh else "account_snapshot_stale")
        elif not left and not right:
            state = "empty"
        else:
            report = check(left, right, as_of_ms=now_ms)
            codes.extend(i.code for i in report.issues)
            if not report.fresh or report.state == "unknown":
                state = "unknown"
            else:
                state = "mismatch" if codes else "matched"
        issues.extend(codes)
        rows.append(
            {
                "id": name,
                "status": state,
                "issues": sorted(set(codes)),
                "left_count": len(left) if left is not None else None,
                "right_count": len(right) if right is not None else None,
            }
        )
        return state

    compare(
        "balance",
        [BalanceSnapshot("USDT", snapshot.wallet_balance, snapshot.available_balance, observed)],
        [BalanceSnapshot("USDT", *snapshot.usdt_balance, observed)]
        if snapshot.usdt_balance
        else None,
        reconcile_balances,
        missing="balance_query_unavailable",
    )

    account_positions = _positions(snapshot.positions, observed)
    risk = snapshot.risk_positions
    risk_positions = _positions(risk, observed) if risk is not None else None
    modes = _position_modes(snapshot.positions)
    mode_issue = modes is None or (risk is not None and modes != _position_modes(risk))
    position_state = compare(
        "positions",
        account_positions,
        risk_positions,
        reconcile_positions,
        missing="position_risk_unavailable",
        differences=["position_mode_mismatch"] if mode_issue else [],
    )
    orders = _workflow_orders(workflows) if workflows is not None else None
    venue = [
        OrderSnapshot(
            o.client_order_id,
            o.symbol,
            o.side,
            o.orig_qty,
            o.executed_qty,
            o.status,
            observed,
            o.order_id,
        )
        for o in snapshot.open_orders
    ]
    venue_ids = {row.client_order_id: row.venue_order_id for row in venue}
    wrong_id = any(
        row.venue_order_id
        and row.client_order_id in venue_ids
        and row.venue_order_id != venue_ids[row.client_order_id]
        for row in orders or ()
    )
    compare(
        "orders",
        orders,
        venue,
        reconcile_orders,
        missing="workflow_orders_unknown",
        differences=["order_id_mismatch"] if wrong_id else [],
    )

    # 工作流仅记录单向成交，不能用多空净额抵消双向持仓。
    replay = (
        _workflow_positions(workflows, now_ms)
        if workflows is not None and modes is not None and set(modes.values()) <= {"BOTH"}
        else None
    )
    compare(
        "workflow_positions",
        replay,
        risk_positions,
        reconcile_positions,
        missing="workflow_positions_unknown",
    )
    # 先汇总本次可核对的项目。缺少独立账本基线时，即使全部一致也只能部分核对。
    states = {row["status"] for row in rows}
    if not fresh:
        status = "unknown"
    elif "mismatch" in states:
        status = "mismatch"
    elif "unknown" in states:
        status = "unknown"
    else:
        status = "partial"
    rows.append({"id": "ledger", "status": "unknown", "issues": ["ledger_baseline_missing"]})
    protection = _protection(
        snapshot, now_ms=now_ms, verified=position_state in {"matched", "empty"}
    )
    # 快照和本地挂单在最大时龄处仍有效，交易所订单从到期毫秒起失效。
    expires_at_ms = observed + MAX_EVIDENCE_AGE_MS + 1
    for row in orders or ():
        if type(row.observed_at_ms) is int and 0 <= now_ms - row.observed_at_ms <= MAX_EVIDENCE_AGE_MS:
            expires_at_ms = min(expires_at_ms, row.observed_at_ms + MAX_EVIDENCE_AGE_MS + 1)
    for order in (*snapshot.open_orders, *(snapshot.algo_orders or ())):
        if now_ms < order.good_till_ms < expires_at_ms:
            expires_at_ms = order.good_till_ms
    return {
        "source": "binance_usdm_demo",
        "as_of_ms": observed,
        "expires_at_ms": expires_at_ms,
        "read_only": True,
        "fresh": fresh,
        "status": status,
        "items": rows,
        "issues": sorted(set(issues)),
        "protection": protection,
        "history_reconciliation_safe": False,
        "account_reconciliation_complete": False,
        "allow_increase": False,
    }
