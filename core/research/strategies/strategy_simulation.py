"""Independent, forward-only research accounts with an immutable execution ledger.

Signals are decisions at a closed bar. The following *received closed bar's open*
is a paper fill proxy, not an exchange fill. Historical bars never create orders.
Funding and slippage remain unknown; reported PnL includes modeled fees and
exchange-forced liquidation losses under the account's selected leverage model.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from typing import Any, Mapping

from core.research.strategies.strategy_fee_schedule import (
    DEMO_FEE_MODEL_VERSION,
    FEE_BASIS,
    LEGACY_FEE_MODEL_VERSION,
    LEGACY_TAKER_FEE_PER_SIDE,
    MAKER_FEE_PER_SIDE,
    TAKER_FEE_PER_SIDE,
)

# 强平口径：两套并存，由账户的执行契约显式选择。
#   bankruptcy_price —— 冻结契约（历史上的全部账户）。按 1/leverage 定破产价，
#     损失恒等于该仓保证金。不能改动：它已写入 335 个账户的执行 hash。
#   binance_tiered  —— 分档维持保证金模型。按币安档位取 mmr，强平价
#     entry×(1 ∓ (1/leverage - mmr))，并给出含滑点的成交价。
LIQUIDATION_MODELS = frozenset({"bankruptcy_price", "binance_tiered"})
DEFAULT_LIQUIDATION_MODEL = "bankruptcy_price"


def _normalize_execution_pair(value: Any) -> str:
    """Return the canonical USDT-M pair key used by frozen tier snapshots."""
    text = str(value).strip().upper().replace("-", "")
    if "/" in text:
        base, quote = text.split("/", 1)
        quote = quote.replace(":USDT", "")
        return f"{base}/{quote}:USDT"
    if text.endswith("USDT"):
        return f"{text[:-4]}/USDT:USDT"
    return text


def _tier_snapshot_provider(spec: Mapping[str, Any] | None) -> Any | None:
    """Load an archived tier snapshot without ever consulting the static table.

    The loader is intentionally imported lazily.  Legacy bankruptcy/static
    diagnostics must remain importable when the snapshot module is absent, but
    a matrix execution contract must fail closed at the call site below.
    """
    if not isinstance(spec, Mapping):
        return None
    raw = spec.get("tier_snapshot")
    if raw is None:
        return None
    try:
        from core.execution.tier_snapshot import load_tier_snapshot
    except (ImportError, ModuleNotFoundError):
        return None
    try:
        return load_tier_snapshot(raw)
    except (TypeError, ValueError, KeyError):
        return None


def _tier_provider_issue(provider: Any | None, model: Mapping[str, Any],
                         pairs: tuple[str, ...]) -> str | None:
    """Return an auditable reason a frozen tier provider cannot execute.

    ``binance_tiered`` is an account-specific execution contract.  A static
    diagnostic table, an unbound provider, or a snapshot for another account
    must never be silently substituted at order time.
    """
    if provider is None:
        return "tier_snapshot_unavailable"
    expected_hash = model.get("tier_snapshot_hash")
    actual_hash = getattr(provider, "snapshot_hash", None)
    if not isinstance(expected_hash, str) or actual_hash != expected_hash:
        return "tier_snapshot_hash_mismatch"
    for pair in pairs:
        try:
            schedule = provider.get_schedule(pair)
        except (AttributeError, KeyError, TypeError, ValueError):
            return f"tier_schedule_missing:{_normalize_execution_pair(pair)}"
        if schedule is None:
            return f"tier_schedule_missing:{_normalize_execution_pair(pair)}"
    return None


def _matrix_leverage(model: Mapping[str, Any], pair: str) -> float:
    values = model.get("leverage_by_symbol")
    if not values:
        return float(model["leverage"])
    wanted = _normalize_execution_pair(pair)
    for key, value in values.items():
        if _normalize_execution_pair(key) == wanted:
            return float(value)
    raise ValueError(f"missing per-symbol leverage for {pair}")


def _pair_execution_model(model: dict, pair: str) -> dict:
    """Return the stop/risk view for one pair without mutating the identity.

    Matrix execution keeps a global leverage ceiling in the identity, while
    stop clamps and signal evidence validation must use the selected symbol's
    actual leverage.  Legacy scalar identities receive the original mapping
    unchanged so their hashes and behavior remain stable.
    """
    if not model.get("leverage_by_symbol"):
        return model
    result = dict(model)
    result["leverage"] = _matrix_leverage(model, pair)
    return result


def _tier_event_fields(evidence: Any) -> dict:
    """Flatten frozen tier provenance onto new tiered event records."""
    if not isinstance(evidence, Mapping):
        return {}
    result = {}
    for key in ("tier_snapshot_hash", "account_scope", "tier_evidence_sha256"):
        value = evidence.get(key)
        if value is not None:
            result[key] = copy.deepcopy(value)
    return result


def _tier_value(tier: Any, *names: str, default: Any = None) -> Any:
    if isinstance(tier, Mapping):
        for name in names:
            if name in tier:
                return tier[name]
    else:
        for name in names:
            if hasattr(tier, name):
                return getattr(tier, name)
    return default


def _tiered_liquidation_price(pair: str, entry_price: float, direction: int,
                              leverage: float, notional: float,
                              tier_provider: Any | None = None) -> tuple[float, dict]:
    """分档维持保证金模型下的强平价。

    逐仓强平价满足 ``(liq - entry)×qty×direction + margin -
    liq×qty×mmr - cumulative = 0``，其中
    ``margin = entry×qty/leverage``。累计维持保证金按每单位数量分摊，解得：

        long : liq = (entry - entry/leverage - cumulative/qty) / (1 - mmr)
        short: liq = (entry + entry/leverage + cumulative/qty) / (1 + mmr)

    与破产价口径（``entry×(1 - 1/leverage)``）相比，分档模型会**更早**触发强平：
    名义价值所在档位的 mmr 越高，强平线越贴近开仓价。这正是旧口径遗漏的成本。

    ⚠️ 档位的 ``max_leverage`` 是交易所的直接开仓约束，必须独立于
    ``mmr >= 1/leverage`` 诊断。任一约束失败时，调用方必须拒绝开仓；这里仍
    返回破产价作为一个不会被使用的确定性回退值，方便把拒绝证据写入事件账。
    """
    from decimal import Decimal

    if tier_provider is None:
        # Legacy scalar identities do not carry an account-frozen snapshot.
        # Keep their diagnostic path compatible with the historical static
        # Binance table; matrix execution is gated before this helper is
        # reached and therefore cannot silently take this fallback.
        try:
            from core.execution.liquidation_model import MaintenanceMarginTier

            tier = MaintenanceMarginTier.get_tier(pair, Decimal(str(notional)))
        except (ImportError, AttributeError, KeyError, TypeError, ValueError):
            tier = None
    else:
        try:
            tier = tier_provider.get_tier(pair, Decimal(str(notional)))
        except (AttributeError, KeyError, TypeError, ValueError):
            tier = None
    snapshot_hash = getattr(tier_provider, "snapshot_hash", None) if tier_provider is not None else None
    account_scope = getattr(tier_provider, "account_scope", None) if tier_provider is not None else None
    schedule_evidence = None
    try:
        schedule = tier_provider.get_schedule(pair) if tier_provider is not None else None
    except (AttributeError, KeyError, TypeError, ValueError):
        schedule = None
    if schedule is not None:
        schedule_evidence = _tier_value(schedule, "evidence_sha256", "evidence_hash")
    if tier is None:
        evidence = {
            "tier_snapshot_hash": snapshot_hash,
            "account_scope": account_scope,
            "tier_evidence_sha256": schedule_evidence,
            "tier_leverage_exceeded": True,
            "maintenance_margin_incompatible": False,
            "tier_rejection_reason": "tier_snapshot_missing_or_unselectable",
        }
        return entry_price * (1 - direction / leverage), evidence
    mmr = float(_tier_value(tier, "maintenance_margin_ratio", "maintenance_margin_rate", "mm_rate"))
    tier_max = float(_tier_value(tier, "initial_leverage", "max_leverage"))
    lower = _tier_value(tier, "notional_floor_usdt", "notional_lower_usdt", "notional_lower", default=Decimal("0"))
    upper = _tier_value(tier, "notional_cap_usdt", "notional_upper_usdt", "notional_upper", default=None)
    if upper is not None:
        try:
            upper = None if not Decimal(str(upper)).is_finite() else float(upper)
        except (TypeError, ValueError):
            upper = None
    inverse_leverage = 1.0 / leverage
    cumulative = float(_tier_value(tier, "cumulative_maintenance_usdt", "cumulative_maintenance", "cum", default=0))
    quantity = notional / entry_price if entry_price else 0.0
    cumulative_per_quantity = cumulative / quantity if quantity else 0.0
    evidence = {"maintenance_margin_rate": mmr,
                "tier_max_leverage": tier_max,
                "inverse_leverage": inverse_leverage,
                "tier_notional_lower": float(lower),
                "tier_notional_upper": upper,
                "tier_cumulative_maintenance_usdt": cumulative,
                "tier_leverage_exceeded": leverage > tier_max,
                "maintenance_margin_incompatible": mmr >= inverse_leverage,
                "tier_snapshot_hash": snapshot_hash,
                "account_scope": account_scope,
                "tier_evidence_sha256": schedule_evidence}
    if evidence["tier_leverage_exceeded"] or evidence["maintenance_margin_incompatible"]:
        evidence["tier_rejection_reason"] = (
            "tier_leverage_exceeded" if evidence["tier_leverage_exceeded"]
            else "maintenance_margin_incompatible")
        return entry_price * (1 - direction * inverse_leverage), evidence
    evidence["tier_rejection_reason"] = None
    if direction == 1:
        price = (entry_price - entry_price * inverse_leverage - cumulative_per_quantity) / (1 - mmr)
    else:
        price = (entry_price + entry_price * inverse_leverage + cumulative_per_quantity) / (1 + mmr)
    return price, evidence


def _entry_quantity(margin: float, leverage: float, price: float, weight: float,
                    *, structural_sizing: bool, plan: dict | None = None,
                    dual_limit: bool = False) -> float:
    """Return the same final quantity for tier validation and fill accounting."""
    if structural_sizing:
        if plan is None:
            raise ValueError("structural sizing requires a frozen plan")
        if dual_limit:
            notional = plan.get("notional_adjusted_for_safety", plan["frozen_notional"])
            return notional / price * weight
        return plan["frozen_quantity"] * weight
    return margin * leverage / price


BAR_MS = 300_000
PAIRS = ("BTC/USDT:USDT", "ETH/USDT:USDT")
TIMEFRAME_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000,
                "1d": 86_400_000}
EXECUTION_VERSION = "independent-paper-next-close-open-100x-liquidation-v2"
EXPERIMENTAL_EXECUTION_VARIANT = "risk-execution-2x2-v1"
# This exact text is part of the historical execution hash.  Keep it as the
# compatibility token while exposing corrected wording for new 2x2 metadata.
LEGACY_BUDGET_RULE = "new entries use remaining margin budget; 30% is equity margin, notional is margin times leverage"
RISK_CAP_BUDGET_RULE = "new entries use remaining margin budget; 30% is equity margin; notional is risk-cap derived and independent of leverage"
# Every value in this historical model contributes to persisted execution
# hashes, including the unused sensitivity rates. Keep it unchanged for any
# definition that predates explicit fee-model versioning.
LEGACY_EXECUTION_MODEL = {
    "version": EXECUTION_VERSION,
    "fill_model": "next_closed_bar_open_proxy",
    "signal_timing": "closed_5m_bar",
    "leverage": 100,
    "target_exposure": 0.30,
    "max_loss_per_trade_usdt": 50.0,
    "risk_stop_pct": 0.005,
    "risk_round_trip_fee": 0.0004,
    "risk_sizing": "notional * (stop_pct + round_trip_fee) <= max_loss_per_trade_usdt",
    "max_positions": 2,
    "max_decision_lag_ms": 90_000,
    "fee_rate_per_side": 0.0002,
    "maker_fee_per_side": 0.0002,
    "taker_fee_per_side": LEGACY_TAKER_FEE_PER_SIDE,
    "fee_basis": "maker_limit_orders_observed_in_live_trades",
    "non_fill_risk": "unknown_limit_order_non_fill; next_open_proxy_assumes_fill",
    "slippage": "unknown",
    "funding": "unknown",
    "budget_rule": LEGACY_BUDGET_RULE,
    "budget_basis": "margin",
    "liquidation": {
        "enabled": True,
        "trigger": "closed_candle_low_high",
        "settlement": "bankruptcy_price_full_margin_loss",
    },
    "simulation_fill_model": True,
}
EXECUTION_MODEL = {
    **copy.deepcopy(LEGACY_EXECUTION_MODEL),
    "fee_model_version": DEMO_FEE_MODEL_VERSION,
    "maker_fee_per_side": MAKER_FEE_PER_SIDE,
    "taker_fee_per_side": TAKER_FEE_PER_SIDE,
    "fee_basis": FEE_BASIS,
}
LIMITATIONS = [
    "前向研究模拟，不向交易所发送订单；成交价是下一根已收盘 K 线开盘价代理。",
    "新手续费模型采用币安 Demo maker 报价 0.02%/边（尚无 maker 成交验证）和实际成交验证的 taker 0.04%/边；旧冻结账户保留原模型与费率。",
    "next-open 代理假设限价单必定成交，未建模限价单未成交风险；滑点与资金费 unknown，不代表真实可成交净收益。",
    "100 倍杠杆下 30% 是保证金预算，名义仓位为保证金乘杠杆；行情波动可能使已有保证金预算被动超标，超标期间拒绝新增仓位。",
    "强平逐根使用已收盘 K 线的 low/high 检查，按破产价结算并损失该仓保证金。",
    "停机或数据断档取消待成交订单，不补造历史成交。",
]

# A fee-model change is an immutable execution change. Older `_100x`
# accounts remain queryable for audit but are excluded from the active loop.
ACTIVE_VARIANT_SUFFIX = "_100x_maker"
# The earlier 100x run used this suffix and a different fee contract.  It is
# retained for audit, but must never enter the current preview/position loop.
ARCHIVED_VARIANT_SUFFIX = "_100x"
SAMPLE_QUALITY_CUTOFF_MS = 1791734400000  # 2026-10-12 00:00 Asia/Shanghai


def sample_annotation(spec: dict, payload: dict) -> dict:
    # Event envelopes keep trade entry time inside their payload. Classify
    # the same trade consistently in both trade and event API projections.
    nested = payload.get("payload")
    if isinstance(nested, dict):
        payload = {**payload, **nested}
    stamp = payload.get("opened_candle_ms", payload.get("candle_ms"))
    if stamp is None:
        return {"sample_quality": "unknown", "eligible_for_factorial_evaluation": False}
    if int(stamp) < SAMPLE_QUALITY_CUTOFF_MS:
        return {"sample_quality": "stop_definition_defect_period",
                "eligible_for_factorial_evaluation": False}
    if spec.get("fnew_design_version") or spec.get("microstructure_experiment_version"):
        population = ("fnew_forward" if spec.get("fnew_design_version")
                      else "microstructure_forward")
        return {"sample_quality": population, "eligible_for_factorial_evaluation": False,
                "eligible_for_population_evaluation": True,
                "sample_population": spec.get("sample_population", population)}
    factorial = bool(spec.get("factorial_design_version"))
    return {"sample_quality": "factorial_forward" if factorial else "legacy_frozen_control",
            "eligible_for_factorial_evaluation": factorial}


def _is_archived_taker_account(strategy_id: str) -> bool:
    return str(strategy_id).startswith("s") and str(strategy_id).endswith(ARCHIVED_VARIANT_SUFFIX)


def _is_active_execution_account(row: dict) -> bool:
    """Whether a persisted account belongs to the live paper-evaluation view.

    The historical view was limited to the current 100x maker contract.  The
    focused 2x2 experiment deliberately adds a versioned execution contract
    with both 30x and 100x arms; its variant marker, rather than leverage,
    makes those arms eligible.  Disabled candidates remain queryable by ID
    for audit but must not enter the active loop.
    """
    execution = row.get("execution") or {}
    if _is_archived_taker_account(row.get("strategy_id", "")):
        return False
    # A disabled persisted account remains queryable by ID for audit, but must
    # be excluded from every active projection.  This applies to retirement
    # SQL updates as well as the pre-existing 2x2 experiment marker.
    if execution.get("execution_enabled") is False:
        return False
    if execution.get("execution_variant") == EXPERIMENTAL_EXECUTION_VARIANT:
        return True
    # Preserve the historical active-loop contract for all non-2x2 rows:
    # legacy 100x accounts are selected by leverage, including definitions
    # whose signal-side service marks execution as blocked for its own reason.
    return execution.get("leverage") == EXECUTION_MODEL.get("leverage", 100)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value) or (positive and value <= 0):
        raise ValueError(f"{name} must be a finite {'positive ' if positive else ''}number")
    return value


def _ms(value: Any, name: str = "timestamp") -> int:
    result = int(value)
    if isinstance(value, bool) or float(value) != result or result < 0:
        raise ValueError(f"{name} must be nonnegative integer milliseconds")
    return result


def _rule_hash(spec: dict) -> str:
    # The signal implementation owns the economic-rule identity. Execution
    # assumptions have an additional independent immutable hash below.
    strategy_id = str(spec.get("strategy_id", ""))
    if strategy_id.startswith(("s32_", "s33_", "s34_", "s35_", "s36_")):
        from core.research.strategies.strategy_fnew import fnew_rule_hash, parse_fnew_identity

        if parse_fnew_identity(strategy_id) is not None:
            return fnew_rule_hash(spec)
    if strategy_id.startswith("s37_"):
        from core.research.strategies.strategy_microstructure import microstructure_rule_hash, parse_microstructure_identity

        if parse_microstructure_identity(strategy_id) is not None:
            return microstructure_rule_hash(spec)
    from core.research.strategies.strategy_factorial import parse_factorial_identity

    if parse_factorial_identity(spec.get("strategy_id")) is not None:
        from core.research.strategies.strategy_factorial_signals import factorial_rule_hash

        return factorial_rule_hash(spec)
    from core.research.strategies.strategy_signals import strategy_rule_hash

    return strategy_rule_hash(spec)


def _atr_execution_risk(spec: dict, fee: float, exit_fee: float) -> dict | None:
    """Opt in without changing any frozen legacy execution assumptions."""
    params = spec.get("params", spec.get("params_frozen", {}))
    mode = spec.get("risk_sizing_mode")
    enabled = isinstance(params, dict) and "risk_stop_atr_mult" in params
    if mode == "entry_pair_atr":
        if not enabled:
            raise ValueError("entry_pair_atr sizing requires explicit risk_stop_atr_mult")
        if spec.get("paired_execution_policy") != "atomic-pair-equal-notional-ohlc-v1":
            raise ValueError("entry_pair_atr requires the supported immutable paired execution policy")
        window = _ms(params.get("atr_window", 14), "atr_window")
        if window < 1:
            raise ValueError("pair atr_window must be positive")
        from core.research.strategies.strategy_fnew import LEGACY_PAIRED_NOTIONAL_FORMULA

        legacy_paired_formula = (
            spec.get("paired_notional_formula") == LEGACY_PAIRED_NOTIONAL_FORMULA
        )
        return {
            "version": "independent-paper-atomic-pair-entry-atr-v1",
            "risk_sizing_mode": "entry_pair_atr",
            "risk_scope": "atomic_pair_portfolio",
            "pair_atr_window": window,
            "risk_stop_atr_mult": _number(params["risk_stop_atr_mult"], "risk_stop_atr_mult", positive=True),
            "max_loss_per_trade_usdt": _number(spec.get("max_loss_per_trade_usdt", 50),
                                                 "max_loss_per_trade_usdt", positive=True),
            "risk_round_trip_fee": 2 * (fee + exit_fee),
            "risk_sizing": (
                "each_leg_notional * (risk_stop_atr_mult * entry_pair_atr_return + "
                "4 * fee_rate_per_side) <= portfolio_risk_budget"
                if legacy_paired_formula else
                "each_leg_notional * (risk_stop_atr_mult * entry_pair_atr_return + "
                "2 * (entry_fee_rate_per_side + exit_fee_rate_per_side)) <= portfolio_risk_budget"
            ),
            "paired_execution_policy": spec["paired_execution_policy"],
            "pair_atr_policy": "synchronous_ohlc_envelope_true_range_actual_entry_v1",
            "entry_atr_policy": "recompute_signal_pair_ohlc_with_actual_next_open_entries_then_freeze",
            "stop_policy": "sum(side * (close / actual_entry - 1)) <= -k * frozen_pair_atr_return;both_legs_next_open",
            "pair_trade_count_policy": "completed_pair_is_one_experimental_sample;leg_events_are_audit_only",
            "liquidation": {**EXECUTION_MODEL["liquidation"],
                            "trigger": "next_open_then_closed_candle_low_high",
                            "peer_open_exit": "synchronized_actual_open",
                            "peer_intrabar_exit": "direction_adverse_closed_bar_extreme;unknown_simultaneous_path",
                            "order_precedence": "whole_pair_open_bankruptcy_before_pending_orders"},
            "risk_budget_limit": "planned_pair_stop_and_fee_only; gaps, close_confirmation, liquidation, unobserved_path and unknown costs may exceed it",
            "atomic_atr_stop_policy": "paired_close_confirmed_aggregate_return",
        }
    if mode not in (None, "entry_atr", "structural"):
        raise ValueError("unsupported risk_sizing_mode")
    if mode == "structural":
        maximum = _number(spec.get("max_loss_per_trade_usdt", 50),
                          "max_loss_per_trade_usdt", positive=True)
        policy = spec.get("notional_policy", "frozen_signal")
        if policy not in {"frozen_signal", "dual_limit"}:
            raise ValueError("structural notional_policy must be frozen_signal or dual_limit")
        stop_policy_version = spec.get("stop_policy_version", "structural-stop-v1")
        if not isinstance(stop_policy_version, str) or not stop_policy_version.strip():
            raise ValueError("stop_policy_version must be a non-empty string")
        clamp_policy = spec.get("stop_clamp_policy", "none")
        clamp_factor = spec.get("stop_liquidation_clamp_factor")
        if clamp_policy not in {"none", "liquidation_distance_fraction"}:
            raise ValueError("unsupported stop_clamp_policy")
        if clamp_policy == "liquidation_distance_fraction":
            if clamp_factor is None:
                raise ValueError("stop clamp policy requires stop_liquidation_clamp_factor")
            clamp_factor = _number(clamp_factor, "stop_liquidation_clamp_factor", positive=True)
            if not math.isclose(clamp_factor, 0.7, rel_tol=0, abs_tol=1e-12):
                raise ValueError("structural stop clamp factor is fixed at 0.7")
        elif clamp_factor is not None:
            raise ValueError("stop_liquidation_clamp_factor requires liquidation clamp policy")
        result = {
            "version": "independent-paper-structural-stop-v1",
            "risk_sizing_mode": "structural",
            "risk_scope": "signal_frozen_quantity",
            "max_loss_per_trade_usdt": maximum,
            "risk_round_trip_fee": fee + exit_fee,
            "risk_sizing": "frozen_signal_quantity;planned_stop_and_fee_only",
            "notional_policy": policy,
            "stop_policy_version": stop_policy_version,
            "stop_execution_mode": spec.get("stop_execution_mode", "close_confirmed"),
            "stop_clamp_policy": clamp_policy,
            "clamp_ratio": clamp_factor,
            "stop_liquidation_clamp_factor": clamp_factor,
            "stop_policy": "frozen_signal_stop_close_confirmed_next_open",
            "open_bankruptcy_breach_policy": "bankruptcy_settlement_before_pending_exits_and_entries;cancel_superseded_exits;intrabar_check_after_next_open_fills",
            "liquidation": {**EXECUTION_MODEL["liquidation"],
                            "trigger": "next_open_then_closed_candle_low_high",
                            "order_precedence": "open_bankruptcy_breach_before_pending_orders"},
            "risk_budget_limit": "frozen_signal_quantity;gaps,close_confirmation,liquidation and unknown costs may exceed it",
            "experiment_id": spec.get("experiment_id", "structural-stop-v1"),
        }
        if not isinstance(result["experiment_id"], str) or not result["experiment_id"].strip():
            raise ValueError("experiment_id must be a non-empty string")
        return result
    if mode == "entry_atr" and not enabled:
        raise ValueError("entry_atr sizing requires explicit risk_stop_atr_mult")
    if not enabled:
        if "max_loss_per_trade_usdt" in spec:
            raise ValueError("configurable risk budget requires entry_atr sizing")
        return None
    multiplier = _number(params["risk_stop_atr_mult"], "risk_stop_atr_mult", positive=True)
    maximum = _number(spec.get("max_loss_per_trade_usdt", 50),
                      "max_loss_per_trade_usdt", positive=True)
    return {
        "version": "independent-paper-next-close-open-100x-entry-atr-v3",
        "risk_sizing_mode": "entry_atr",
        "risk_stop_atr_mult": multiplier,
        "max_loss_per_trade_usdt": maximum,
        "risk_round_trip_fee": fee + exit_fee,
        "risk_sizing": "notional * (risk_stop_atr_mult * entry_atr / entry_price + round_trip_fee) <= max_loss_per_trade_usdt",
        "entry_atr_policy": "freeze_signal_evidence_atr_at_next_open_fill",
        "stop_policy": "fixed_entry_atr_close_confirmed_next_open",
        "open_bankruptcy_breach_policy": "bankruptcy_settlement_before_pending_exits_and_entries;cancel_superseded_exits;intrabar_check_after_next_open_fills",
        "liquidation": {**EXECUTION_MODEL["liquidation"],
                        "trigger": "next_open_then_closed_candle_low_high",
                        "order_precedence": "open_bankruptcy_breach_before_pending_orders"},
        "risk_budget_limit": "planned_stop_and_fee_only; gaps, close_confirmation, liquidation and unknown costs may exceed it",
        "atomic_atr_stop_policy": "unsupported_until_pair_stop_is_implemented",
    }


def _entry_atr(evidence: Any) -> float | None:
    if not isinstance(evidence, dict):
        return None
    try:
        return _number(evidence.get("atr"), "entry_atr", positive=True)
    except (TypeError, ValueError, OverflowError):
        return None


def _stop_clamp(price: float, direction: int, raw_stop: float,
                model: dict) -> dict:
    """Apply an explicit liquidation-distance clamp without changing notional."""
    raw_distance = abs(price - raw_stop)
    liquidation_distance = 1.0 / model["leverage"]
    factor = model.get("stop_liquidation_clamp_factor")
    if factor is None:
        return {
            "stop_level": raw_stop,
            "raw_stop_level": raw_stop,
            "raw_stop_distance": raw_distance,
            "raw_stop_distance_pct": raw_distance / price,
            "clamped_stop_level": raw_stop,
            "clamped_stop_distance": raw_distance,
            "clamped_stop_distance_pct": raw_distance / price,
            "clamp_flag": False,
            "clamp_ratio": None,
            "liquidation_distance": liquidation_distance,
        }
    maximum_distance = price * liquidation_distance * factor
    clamped = raw_distance > maximum_distance
    distance = min(raw_distance, maximum_distance)
    stop = price - direction * distance
    return {
        "stop_level": stop,
        "raw_stop_level": raw_stop,
        "raw_stop_distance": raw_distance,
        "raw_stop_distance_pct": raw_distance / price,
        "clamped_stop_level": stop,
        "clamped_stop_distance": distance,
        "clamped_stop_distance_pct": distance / price,
        "clamp_flag": clamped,
        "clamp_ratio": factor,
        "liquidation_distance": liquidation_distance,
    }
def _audit_atr_evidence(evidence: Any) -> Any:
    """Keep rejected non-finite ATR evidence serializable in the audit log."""
    result = copy.deepcopy(evidence)
    if isinstance(result, dict) and "atr" in result:
        value = result["atr"]
        try:
            _json(value)
        except (TypeError, ValueError):
            result["atr"] = {"invalid_value": repr(value), "invalid_type": type(value).__name__}
    try:
        _json(result)
    except (TypeError, ValueError):
        result = {"invalid_evidence": repr(result), "invalid_type": type(result).__name__}
    return result


_STRUCTURAL_AUDIT_FIELDS = (
    "stop_spec_id", "stop_policy_version", "structure_anchor_candle_ms",
    "structure_lookback", "structure_inputs_hash", "stop_direction",
    "entry_price", "raw_stop_level", "raw_stop_distance", "raw_stop_distance_pct",
    "signal_raw_stop_level", "signal_raw_stop_distance", "signal_raw_stop_distance_pct",
    "signal_clamped_stop_level", "signal_clamped_stop_distance", "signal_clamp_flag",
    "signal_liquidation_distance",
    "execution_raw_distance", "execution_raw_distance_pct",
    "execution_clamped_distance", "execution_clamped_distance_pct",
    "execution_stop_level", "clamped_stop_level", "clamped_stop_distance",
    "clamped_stop_distance_pct", "clamp_flag", "clamp_ratio", "liquidation_distance",
    "stop_execution_mode", "stop_clamp_policy",
    "frozen_notional", "frozen_quantity", "frozen_quantity_primary",
    "notional_sizing_role",
    "actual_notional_at_fill", "notional_drift", "notional_drift_ratio",
    "notional_adjusted_for_safety", "notional_policy", "signal_id", "signal_candle_ms",
)


def _structural_audit_fields(source: dict) -> dict:
    """Expose structural stop audit values at event payload top level."""
    risk = source.get("risk_sizing") if isinstance(source.get("risk_sizing"), dict) else {}
    result = {}
    for key in _STRUCTURAL_AUDIT_FIELDS:
        if key in source:
            result[key] = copy.deepcopy(source[key])
        elif key in risk:
            result[key] = copy.deepcopy(risk[key])
    return result


def _entry_atr_plan(order: dict, price: float, model: dict) -> dict | None:
    atr = _entry_atr(order.get("evidence"))
    if atr is None:
        return None
    multiplier = model["risk_stop_atr_mult"]
    distance = multiplier * atr
    raw_stop = price - order["direction"] * distance
    stop_fields = _stop_clamp(price, order["direction"], raw_stop, model)
    distance_pct = stop_fields["clamped_stop_distance_pct"]
    denominator = stop_fields["raw_stop_distance_pct"] + model["risk_round_trip_fee"]
    if not math.isfinite(denominator) or denominator <= 0:
        return None
    notional = model["max_loss_per_trade_usdt"] / denominator
    if (not all(math.isfinite(value) for value in
                (distance, stop_fields["stop_level"], distance_pct, notional))
            or min(stop_fields["stop_level"], distance_pct, notional) <= 0):
        return None
    plan = {"mode": "entry_atr", "entry_atr": atr, "entry_price": price,
            "risk_stop_atr_mult": multiplier, **stop_fields,
            "stop_distance_pct": distance_pct,
            "max_loss_per_trade_usdt": model["max_loss_per_trade_usdt"],
            "round_trip_fee": model["risk_round_trip_fee"],
            "risk_cap_notional": notional,
            "atr_signal_candle_ms": order["signal_candle_ms"],
            "limit_basis": "planned_stop_and_fee_only"}
    if model.get("stop_liquidation_clamp_factor") is not None:
        plan["notional_policy"] = "risk_cap_raw"
        plan["clamp_policy"] = model["stop_clamp_policy"]
    return plan


def _structural_stop_plan(order: dict, price: float, model: dict) -> dict | None:
    """Consume a signal-frozen structural stop; never derive it from ATR."""
    evidence = order.get("evidence")
    if not isinstance(evidence, dict):
        return None
    try:
        required = (
            "stop_spec_id", "stop_policy_version", "structure_anchor_candle_ms",
            "structure_lookback", "structure_inputs_hash", "stop_direction",
            "entry_price", "raw_stop_level", "raw_stop_distance",
            "raw_stop_distance_pct", "clamped_stop_level", "clamped_stop_distance",
            "clamp_flag", "signal_id", "signal_candle_ms",
            "frozen_notional", "frozen_quantity", "notional_policy",
            "stop_execution_mode", "stop_clamp_policy", "clamp_ratio",
            "liquidation_distance",
        )
        if any(key not in evidence for key in required):
            return None
        if evidence.get("risk_sizing_mode") != "structural":
            return None
        raw_entry = _number(evidence["entry_price"], "structural entry_price", positive=True)
        raw_stop = _number(evidence["raw_stop_level"], "raw_stop_level", positive=True)
        frozen_notional = _number(evidence["frozen_notional"], "frozen_notional", positive=True)
        frozen_quantity = _number(evidence["frozen_quantity"], "frozen_quantity", positive=True)
        anchor_ms = _ms(evidence["structure_anchor_candle_ms"],
                        "structure_anchor_candle_ms")
        signal_ms = _ms(evidence["signal_candle_ms"], "signal_candle_ms")
        lookback = evidence["structure_lookback"]
        if (isinstance(lookback, bool) or not isinstance(lookback, int)
                or lookback <= 0 or anchor_ms >= signal_ms):
            return None
        for field in ("structure_inputs_hash", "signal_id"):
            value = evidence[field]
            if not isinstance(value, str) or not value.strip():
                return None
        if "signal_candle_ms" in order:
            if _ms(order["signal_candle_ms"], "order signal_candle_ms") != signal_ms:
                return None
        if "expected_fill_candle_ms" in order:
            if _ms(order["expected_fill_candle_ms"], "expected_fill_candle_ms") <= signal_ms:
                return None
        stop_spec_id = evidence["stop_spec_id"]
        stop_policy_version = evidence["stop_policy_version"]
        direction = order["direction"]
        if direction not in (-1, 1) or evidence["stop_direction"] != direction:
            return None
        if not isinstance(stop_spec_id, str) or not stop_spec_id:
            return None
        if not isinstance(stop_policy_version, str) or not stop_policy_version:
            return None
        if direction * (raw_entry - raw_stop) <= 0:
            return None
        raw_distance = abs(raw_entry - raw_stop)
        signal_liquidation_distance = _number(
            evidence["liquidation_distance"], "liquidation_distance", positive=True)
        if not math.isclose(signal_liquidation_distance, 1 / model["leverage"],
                            rel_tol=1e-8, abs_tol=1e-10):
            return None
        if not math.isclose(
                raw_distance, _number(evidence["raw_stop_distance"], "raw_stop_distance"),
                rel_tol=1e-8, abs_tol=1e-10):
            return None
        if not math.isclose(
                raw_distance / raw_entry,
                _number(evidence["raw_stop_distance_pct"], "raw_stop_distance_pct"),
                rel_tol=1e-8, abs_tol=1e-10):
            return None
        signal_clamped_distance = _number(
            evidence["clamped_stop_distance"], "clamped_stop_distance", positive=True)
        signal_clamped_level = _number(
            evidence["clamped_stop_level"], "clamped_stop_level", positive=True)
        signal_clamp_flag = evidence["clamp_flag"]
        if not isinstance(signal_clamp_flag, bool):
            return None
        signal_factor = evidence["clamp_ratio"]
        maximum_signal_distance = (
            raw_entry * signal_liquidation_distance * float(signal_factor)
            if signal_factor is not None else raw_distance)
        expected_signal_distance = min(raw_distance, maximum_signal_distance)
        if not math.isclose(signal_clamped_distance, expected_signal_distance,
                            rel_tol=1e-8, abs_tol=1e-10):
            return None
        if not math.isclose(signal_clamped_level,
                            raw_entry - direction * expected_signal_distance,
                            rel_tol=1e-8, abs_tol=1e-10):
            return None
        if signal_clamp_flag != (raw_distance > maximum_signal_distance):
            return None
        if evidence["notional_policy"] not in {"frozen_signal", "dual_limit"}:
            return None
        if evidence["notional_policy"] != model["notional_policy"]:
            return None
        if evidence["stop_policy_version"] != model["stop_policy_version"]:
            return None
        if evidence["stop_execution_mode"] != model.get("stop_execution_mode", "close_confirmed"):
            return None
        if evidence["stop_clamp_policy"] != model.get("stop_clamp_policy", "none"):
            return None
        model_factor = model.get("stop_liquidation_clamp_factor")
        evidence_factor = evidence["clamp_ratio"]
        if model_factor is None:
            if evidence_factor is not None:
                return None
        elif evidence_factor is None or not math.isclose(
                float(evidence_factor), float(model_factor), rel_tol=0, abs_tol=1e-12):
            return None
        if not math.isclose(frozen_quantity * raw_entry, frozen_notional,
                            rel_tol=1e-8, abs_tol=1e-8):
            return None
        # A next-open fill that has already crossed the frozen signal stop is
        # deliberately rejected.  Replacing it with a newly computed stop
        # would turn a causal signal into a wrong-side position.
        if (direction == 1 and price <= raw_stop) or (direction == -1 and price >= raw_stop):
            return None
        execution_raw_distance = abs(price - raw_stop)
        liquidation_distance = 1.0 / model["leverage"]
        factor = model.get("stop_liquidation_clamp_factor")
        maximum_distance = (price * liquidation_distance * factor
                            if factor is not None else execution_raw_distance)
        execution_clamped_distance = min(execution_raw_distance, maximum_distance)
        clamp_flag = execution_raw_distance > maximum_distance
        execution_stop = (price - direction * execution_clamped_distance
                          if clamp_flag else raw_stop)
        if direction * (price - execution_stop) <= 0:
            return None
        fields = {
            "stop_level": execution_stop,
            "raw_stop_level": raw_stop,
            "raw_stop_distance": raw_distance,
            "raw_stop_distance_pct": raw_distance / raw_entry,
            "clamped_stop_level": execution_stop,
            "clamped_stop_distance": execution_clamped_distance,
            "clamped_stop_distance_pct": execution_clamped_distance / price,
            "clamp_flag": clamp_flag,
            "clamp_ratio": factor,
            "liquidation_distance": liquidation_distance,
            "stop_direction": direction,
            "execution_raw_distance": execution_raw_distance,
            "execution_raw_distance_pct": execution_raw_distance / price,
            "execution_clamped_distance": execution_clamped_distance,
            "execution_clamped_distance_pct": execution_clamped_distance / price,
            "execution_stop_level": execution_stop,
            "signal_raw_stop_level": raw_stop,
            "signal_raw_stop_distance": raw_distance,
            "signal_raw_stop_distance_pct": raw_distance / raw_entry,
        }
        if "clamped_stop_level" in evidence:
            fields["signal_clamped_stop_level"] = _number(
                evidence["clamped_stop_level"], "signal_clamped_stop_level", positive=True)
        if "clamped_stop_distance" in evidence:
            fields["signal_clamped_stop_distance"] = _number(
                evidence["clamped_stop_distance"], "signal_clamped_stop_distance", positive=True)
        if "clamp_flag" in evidence:
            fields["signal_clamp_flag"] = bool(evidence["clamp_flag"])
        if "liquidation_distance" in evidence:
            fields["signal_liquidation_distance"] = _number(
                evidence["liquidation_distance"], "signal_liquidation_distance", positive=True)
        actual_notional_at_fill = frozen_quantity * price
        plan = {
            "mode": "structural", "entry_price": price,
            "stop_spec_id": stop_spec_id,
            "stop_policy_version": stop_policy_version,
            "frozen_notional": frozen_notional,
            "frozen_quantity": frozen_quantity,
            "risk_cap_notional": frozen_notional,
            "max_loss_per_trade_usdt": model["max_loss_per_trade_usdt"],
            "round_trip_fee": model["risk_round_trip_fee"],
            "notional_policy": model["notional_policy"],
            "stop_distance_pct": fields["clamped_stop_distance_pct"],
            "frozen_quantity_primary": model["notional_policy"] == "frozen_signal",
            "notional_sizing_role": (
                "primary_frozen_quantity" if model["notional_policy"] == "frozen_signal"
                else "secondary_dual_limit"),
            "actual_notional_at_fill": actual_notional_at_fill,
            "notional_drift": actual_notional_at_fill - frozen_notional,
            "notional_drift_ratio": actual_notional_at_fill / frozen_notional - 1,
            "planned_loss_usdt": actual_notional_at_fill *
                (fields["clamped_stop_distance_pct"] + model["risk_round_trip_fee"]),
            "risk_sizing_mode": "structural",
            "stop_execution_mode": model.get("stop_execution_mode", "close_confirmed"),
            "stop_clamp_policy": model.get("stop_clamp_policy", "none"),
            **fields,
        }
        for key in ("structure_anchor_candle_ms", "structure_lookback",
                    "structure_inputs_hash", "signal_id", "signal_candle_ms"):
            if key in evidence:
                plan[key] = copy.deepcopy(evidence[key])
        if model.get("notional_policy") == "dual_limit":
            safety = model["max_loss_per_trade_usdt"] / (
                fields["clamped_stop_distance_pct"] + model["risk_round_trip_fee"])
            plan["notional_adjusted_for_safety"] = min(frozen_notional, safety)
        return plan
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def execution_pairs(spec: dict) -> tuple[str, ...]:
    """Return the actual trade legs, separate from research/data universe.

    Generation-2 specifications can include auxiliary symbols (for example
    the 20 symbols used to calculate breadth).  Only explicit exchange pair
    strings are eligible for orders; callers may keep the wider research
    universe in ``data_universe``/``universe`` for indicator inputs.
    """
    configured = spec.get("execution_universe")
    if configured is None:
        configured = spec.get("universe", PAIRS)
    result = []
    for value in configured:
        value = str(value)
        if "/" in value and value not in result:
            result.append(value)
    if not result:
        result = list(PAIRS)
    return tuple(result)


def execution_identity(spec: dict) -> dict:
    fee_version = spec.get("fee_model_version", LEGACY_FEE_MODEL_VERSION)
    if fee_version == LEGACY_FEE_MODEL_VERSION:
        base_model = LEGACY_EXECUTION_MODEL
    elif fee_version == DEMO_FEE_MODEL_VERSION:
        base_model = EXECUTION_MODEL
    else:
        raise ValueError("unsupported fee_model_version")
    initial = _number(spec.get("initial_capital", 10_000), "initial_capital", positive=True)
    fee = _number(spec.get("fee_rate_per_side", 0.0002), "fee_rate_per_side")
    if fee < 0 or fee >= 0.01:
        raise ValueError("fee_rate_per_side must be in [0, 0.01)")
    if fee_version == DEMO_FEE_MODEL_VERSION and fee not in {MAKER_FEE_PER_SIDE, TAKER_FEE_PER_SIDE}:
        raise ValueError("Demo fee_model_version requires the Demo maker or taker fee rate")
    timeframe = str(spec.get("timeframe", "5m"))
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"unsupported execution timeframe: {timeframe}")
    pairs = execution_pairs(spec)
    risk = spec.get("position_budget", {})
    leverage = _number(risk.get("leverage", 100), "leverage", positive=True)
    leverage_by_symbol_raw = risk.get("leverage_by_symbol")
    matrix_mode = leverage_by_symbol_raw is not None
    leverage_by_symbol: dict[str, float] = {}
    if matrix_mode:
        if not isinstance(leverage_by_symbol_raw, Mapping) or not leverage_by_symbol_raw:
            raise ValueError("leverage_by_symbol must be a non-empty mapping")
        for raw_pair, raw_value in leverage_by_symbol_raw.items():
            pair = _normalize_execution_pair(raw_pair)
            if pair in leverage_by_symbol:
                raise ValueError(f"duplicate per-symbol leverage: {pair}")
            value = _number(raw_value, f"leverage_by_symbol[{raw_pair}]", positive=True)
            if value > leverage:
                raise ValueError(f"{pair} leverage exceeds global maximum")
            leverage_by_symbol[pair] = value
        expected = {_normalize_execution_pair(pair) for pair in pairs}
        missing = sorted(expected - set(leverage_by_symbol))
        extra = sorted(set(leverage_by_symbol) - expected)
        if missing:
            raise ValueError("missing per-symbol leverage: " + ", ".join(missing))
        if extra:
            raise ValueError("unknown per-symbol leverage: " + ", ".join(extra))
        if spec.get("liquidation_model") != "binance_tiered":
            raise ValueError("per-symbol leverage requires liquidation_model binance_tiered")
        raw_snapshot = spec.get("tier_snapshot")
        snapshot_hash = (getattr(raw_snapshot, "snapshot_hash", None)
                         if raw_snapshot is not None else None)
        if isinstance(raw_snapshot, Mapping):
            snapshot_hash = raw_snapshot.get("snapshot_hash")
        if not isinstance(snapshot_hash, str) or not snapshot_hash.strip():
            raise ValueError("per-symbol leverage requires a frozen tier_snapshot hash")
    else:
        snapshot_hash = None
    execution_variant = spec.get("execution_variant")
    if risk.get("target_exposure", .30) != .30 or risk.get("max_positions", 2) != 2:
        raise ValueError("execution requires 30% margin exposure and two slots")
    if (not matrix_mode and execution_variant != EXPERIMENTAL_EXECUTION_VARIANT
            and leverage != 100):
        raise ValueError("the frozen execution version requires leverage 100")
    if (not matrix_mode and execution_variant == EXPERIMENTAL_EXECUTION_VARIANT
            and leverage not in {30, 100}):
        raise ValueError("2x2 execution requires leverage 30 or 100")
    # ``fee_rate_per_side`` is the entry-leg rate.  The legacy model has no
    # separate exit field so its persisted hash and historical fills remain
    # unchanged.  Explicit Demo identities model the observed market exit as
    # taker and therefore get a distinct execution contract.
    exit_fee = fee
    model = dict(copy.deepcopy(base_model), initial_capital=initial, fee_rate_per_side=fee,
                 leverage=leverage, timeframe=timeframe,
                 bar_ms=TIMEFRAME_MS[timeframe], execution_universe=list(pairs),
                 signal_timing=f"closed_{timeframe}_bar",
                 research_timeframe=str(spec.get("research_timeframe", timeframe)),
                 research_universe=list(spec.get("research_universe",
                                                spec.get("universe", pairs))))
    if matrix_mode:
        model["leverage_by_symbol"] = dict(sorted(leverage_by_symbol.items()))
        model["tier_snapshot_hash"] = snapshot_hash
        raw_snapshot = spec.get("tier_snapshot")
        if isinstance(raw_snapshot, Mapping):
            for key in ("account_scope", "as_of_utc"):
                if raw_snapshot.get(key) is not None:
                    model[f"tier_snapshot_{key}"] = raw_snapshot[key]
    # ``exit_fee_rate_per_side`` is an explicit opt-in so old Demo identities
    # created before the taker-exit correction keep their persisted hash and
    # audit history. New Demo definitions should carry this field.
    explicit_exit_fee = fee_version == DEMO_FEE_MODEL_VERSION and "exit_fee_rate_per_side" in spec
    if explicit_exit_fee:
        exit_fee = _number(spec.get("exit_fee_rate_per_side", TAKER_FEE_PER_SIDE),
                           "exit_fee_rate_per_side")
        if exit_fee < 0 or exit_fee >= 0.01:
            raise ValueError("exit_fee_rate_per_side must be in [0, 0.01)")
        model["exit_fee_rate_per_side"] = exit_fee
        # The explicit Demo contract charges maker on entry and market-taker
        # on exit. Bind the combined rate into risk sizing as well as close
        # accounting; otherwise the cap would still be understated by 2bp.
        model["risk_round_trip_fee"] = fee + exit_fee
    if execution_variant is not None:
        if execution_variant != EXPERIMENTAL_EXECUTION_VARIANT:
            raise ValueError("unsupported execution_variant")
        model["execution_variant"] = execution_variant
    # This is deliberately opt-in.  Omitting the field preserves the exact
    # historical execution model and hash for frozen accounts.  New factorial
    # accounts can explicitly select the OHLC intrabar stop variant.
    stop_mode = spec.get("stop_execution_mode")
    if stop_mode is not None:
        if stop_mode not in {"close_confirmed", "intrabar"}:
            raise ValueError("stop_execution_mode must be close_confirmed or intrabar")
        model["stop_execution_mode"] = stop_mode
    # 同为 opt-in：省略该字段即保留冻结的破产价契约与历史 hash。
    # 新账户可显式选择分档维持保证金模型。
    liquidation_model = spec.get("liquidation_model")
    if liquidation_model is not None:
        if liquidation_model not in LIQUIDATION_MODELS:
            raise ValueError(
                "liquidation_model must be one of " + "/".join(sorted(LIQUIDATION_MODELS)))
        model["liquidation_model"] = liquidation_model
        if liquidation_model == "binance_tiered":
            raw_snapshot = spec.get("tier_snapshot")
            snapshot_hash = (getattr(raw_snapshot, "snapshot_hash", None)
                             if raw_snapshot is not None else None)
            if isinstance(raw_snapshot, Mapping):
                snapshot_hash = raw_snapshot.get("snapshot_hash")
            # Per-symbol leverage is a live execution contract and always
            # requires a frozen snapshot. A scalar tiered identity may still be
            # used for the historical/static diagnostic path when no snapshot
            # was supplied; an explicitly supplied snapshot remains validated.
            snapshot_required = matrix_mode or raw_snapshot is not None
            if snapshot_required:
                if not isinstance(snapshot_hash, str) or not snapshot_hash.strip():
                    raise ValueError("binance_tiered requires a frozen tier_snapshot")
                model["tier_snapshot_hash"] = snapshot_hash
                if isinstance(raw_snapshot, Mapping):
                    for key in ("account_scope", "as_of_utc"):
                        if raw_snapshot.get(key) is not None:
                            model[f"tier_snapshot_{key}"] = raw_snapshot[key]
            # 分档模型需要真实的逐仓杠杆档位；把口径写进契约，审计可复现。
            model["liquidation"] = {
                **model.get("liquidation", {}),
                "model": "binance_tiered",
                "trigger": "closed_candle_low_high_dual_path",
                "margin_rate_source": ("frozen_account_tier_snapshot"
                                        if snapshot_required
                                        else "binance_usdt_m_maintenance_tiers"),
                "settlement": "crossing_price_proxy_without_adverse_tick_slippage",
                "fallback": ("none_for_matrix"
                              if snapshot_required
                              else "static_table_for_scalar_diagnostics"),
            }
            if snapshot_required:
                provider = _tier_snapshot_provider(spec)
                provider_issue = _tier_provider_issue(
                    provider, model, tuple(model["execution_universe"]))
                if provider_issue is not None:
                    raise ValueError("binance_tiered requires a valid frozen tier snapshot: "
                                     + provider_issue)
    atr_risk = _atr_execution_risk(spec, fee, exit_fee)
    if atr_risk is not None:
        model.update(atr_risk)
        model.pop("risk_stop_pct")
        clamp_factor = spec.get("stop_liquidation_clamp_factor")
        if model.get("risk_sizing_mode") == "entry_atr" and clamp_factor is not None:
            clamp_factor = _number(clamp_factor, "stop_liquidation_clamp_factor", positive=True)
            if not math.isclose(clamp_factor, 0.7, rel_tol=0, abs_tol=1e-12):
                raise ValueError("entry_atr stop clamp factor is fixed at 0.7")
            policy = spec.get("stop_clamp_policy", "liquidation_distance_fraction")
            if policy != "liquidation_distance_fraction":
                raise ValueError("unsupported stop_clamp_policy")
            model.update(stop_clamp_policy=policy, clamp_ratio=clamp_factor,
                         stop_liquidation_clamp_factor=clamp_factor,
                         notional_policy="risk_cap_raw")
        elif model.get("risk_sizing_mode") == "entry_atr" and spec.get("stop_clamp_policy") is not None:
            raise ValueError("stop_clamp_policy requires stop_liquidation_clamp_factor")
    if liquidation_model == "binance_tiered":
        # _atr_execution_risk/_structural_execution_risk carry the legacy
        # bankruptcy metadata. Restore the selected tier contract after that
        # merge so the persisted identity describes the actual proxy fill.
        model["liquidation"] = {
            **model.get("liquidation", {}),
            "model": "binance_tiered",
            "trigger": "closed_candle_low_high_dual_path",
            "margin_rate_source": ("frozen_account_tier_snapshot"
                                    if model.get("tier_snapshot_hash")
                                    else "binance_usdt_m_maintenance_tiers"),
            "settlement": "crossing_price_proxy_without_adverse_tick_slippage",
            "fallback": ("none" if model.get("tier_snapshot_hash")
                          else "static_table_for_scalar_diagnostics"),
        }
    aggregate_risk_cap = spec.get("aggregate_risk_cap", False)
    if not isinstance(aggregate_risk_cap, bool):
        raise ValueError("aggregate_risk_cap must be boolean")
    if aggregate_risk_cap and model.get("risk_sizing_mode") in {
        "entry_atr", "structural", "entry_pair_atr"
    }:
        raise ValueError(
            "aggregate_risk_cap currently supports only fixed-stop regular accounts"
        )
    if matrix_mode and aggregate_risk_cap:
        raise ValueError("aggregate_risk_cap is not yet defined for per-symbol leverage")
    if stop_mode == "intrabar":
        model["stop_policy"] = (
            "frozen_structural_intrabar_ohlc_stop_first_open_gap"
            if model.get("risk_sizing_mode") == "structural" else
            "fixed_entry_atr_intrabar_ohlc_stop_first_open_gap"
            if atr_risk is not None else
            "fixed_pct_intrabar_ohlc_stop_first_open_gap")
    if "execution_enabled" in spec:
        if not isinstance(spec["execution_enabled"], bool):
            raise ValueError("execution_enabled must be boolean")
        model["execution_enabled"] = spec["execution_enabled"]
        if not spec["execution_enabled"]:
            reason = spec.get("blocked_execution_reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("disabled execution requires blocked_execution_reason")
            model["blocked_execution_reason"] = reason
    if aggregate_risk_cap:
        model.update(
            aggregate_risk_cap=True,
            aggregate_risk_cap_scope="strategy_id+opened_candle_ms",
            aggregate_risk_cap_version="planned_loss_v1",
        )
    # The separate signal-side key is only meaningful for the explicitly
    # versioned 2x2 candidates.  Frozen factorial/Fnew definitions also carry
    # ``signal_rule_hash`` as evidence, but their persisted account identity is
    # the full rule hash and must remain unchanged.
    if execution_variant == EXPERIMENTAL_EXECUTION_VARIANT:
        rule_hash = (spec.get("signal_rule_hash") or spec.get("canonical_rule_hash")
                     or _rule_hash(spec))
    else:
        rule_hash = _rule_hash(spec)
    if not isinstance(rule_hash, str) or not rule_hash:
        raise ValueError("signal_rule_hash must be a non-empty string")
    # Correct the descriptive contract for the focused 2x2 population.  The
    # risk cap, rather than leverage, determines planned notional; leverage
    # changes margin usage and liquidation distance only.
    hash_model = model
    if execution_variant == EXPERIMENTAL_EXECUTION_VARIANT:
        model["budget_rule"] = RISK_CAP_BUDGET_RULE
        # Existing 2x2 rows were created with the legacy description.  Hash
        # only this descriptive token using its historical value so restart
        # validation accepts those frozen identities without a DB mutation.
        hash_model = copy.deepcopy(model)
        hash_model["budget_rule"] = LEGACY_BUDGET_RULE
    return {"rule_hash": rule_hash, "execution_hash": _hash(hash_model), "execution": model}


def initial_state(spec: dict, observed_boundary_ms: int) -> dict:
    identity = execution_identity(spec)
    capital = identity["execution"]["initial_capital"]
    return {
        "strategy_id": str(spec["strategy_id"]), "cash": capital,
        "realized_pnl": 0.0, "fees_paid": 0.0, "positions": {}, "pending_orders": [],
        "last_candle_ms": None, "last_candle_fingerprint": None,
        "last_observed_at_ms": None, "observed_boundary_ms": _ms(observed_boundary_ms),
        "closed_trade_count": 0, "winning_trade_count": 0, "peak_equity": capital,
        "max_drawdown_ratio": 0.0, "warmup": {"ready": False, "reason": "awaiting_data"},
        "status": "warming_up", "rule_hash": identity["rule_hash"],
        "execution_hash": identity["execution_hash"],
    }


def _mark(state: dict, prices: dict[str, float] | None = None) -> dict:
    prices = prices or {}
    margin, unrealized, gross, open_fees = 0.0, 0.0, 0.0, 0.0
    for pair, position in state["positions"].items():
        price = prices.get(pair, position.get("mark_price", position["entry_price"]))
        position["mark_price"] = price
        pnl = position["direction"] * position["quantity"] * (price - position["entry_price"])
        position["unrealized_pnl"] = pnl
        position["notional"] = position["quantity"] * price
        margin += position["margin"]
        unrealized += pnl
        gross += position["notional"]
        open_fees += position["entry_fee"]
    equity = state["cash"] + margin + unrealized
    return {"equity": equity, "margin_used": margin, "gross_notional": gross,
            "unrealized_pnl": unrealized, "open_entry_fees": open_fees}


def _warmup(signal: dict, fallback: dict,
            required_pairs: tuple[str, ...] = PAIRS) -> dict:
    value = copy.deepcopy(signal.get("warmup", fallback))
    if isinstance(value, dict) and required_pairs and all(pair in value for pair in required_pairs):
        pairs = [value[pair] for pair in required_pairs]
        return {"ready": bool(signal.get("ready")),
                "valid_bars": min(item.get("valid_bars", 0) for item in pairs),
                "required_bars": max(item.get("required_bars", 0) for item in pairs),
                "reason": "ready" if signal.get("ready") else "; ".join(
                    str(item.get("reason", "awaiting_data")) for item in pairs if not item.get("ready")),
                "by_pair": value}
    return value


def _validate_candles(candles_by_pair: dict, observed_at_ms: int, *, bar_ms: int = BAR_MS,
                      allowed_pairs: tuple[str, ...] = PAIRS) -> tuple[dict, int]:
    if not candles_by_pair:
        raise ValueError("closed candle batch is empty")
    candles = {}
    for pair, values in candles_by_pair.items():
        if pair not in allowed_pairs:
            raise ValueError("unexpected pair in closed candle batch")
        if isinstance(values, list):
            if not values:
                continue
            values = values[-1]
        if not isinstance(values, dict):
            raise ValueError("closed candle must be a dict")
        candle = copy.deepcopy(values)
        candle["timestamp"] = _ms(candle["timestamp"])
        if candle["timestamp"] % bar_ms:
            raise ValueError("candle timestamp is not aligned to execution timeframe")
        if candle.get("extras", {}).get("closed") is not True:
            raise ValueError("execution requires explicitly closed candles")
        if candle["timestamp"] + bar_ms > observed_at_ms:
            raise ValueError("execution rejects future/unclosed candles")
        for field in ("open", "high", "low", "close"):
            candle[field] = _number(candle[field], field, positive=True)
        if not (candle["low"] <= min(candle["open"], candle["close"])
                <= max(candle["open"], candle["close"]) <= candle["high"]):
            raise ValueError("inconsistent OHLC")
        candle["volume"] = _number(candle.get("volume", 0), "volume")
        if candle["volume"] < 0:
            raise ValueError("negative volume")
        candles[pair] = candle
    timestamps = {bar["timestamp"] for bar in candles.values()}
    if len(timestamps) != 1:
        raise ValueError("closed candle batch timestamps must match")
    return candles, timestamps.pop()


def apply_closed_batch(state: dict, spec: dict, candles_by_pair: dict, signal: dict,
                       observed_at_ms: int, session_boundary_ms: int) -> tuple[dict, list[dict]]:
    """Pure state transition; caller atomically persists state plus every event.

    The only place that creates fills. Repeated bars are idempotent, revised bars
    are rejected, and a missed contiguous bar cancels orders rather than replaying.
    """
    observed_at_ms = _ms(observed_at_ms, "observed_at_ms")
    session_boundary_ms = _ms(session_boundary_ms, "session_boundary_ms")
    identity = execution_identity(spec)
    bar_ms = identity["execution"]["bar_ms"]
    allowed_pairs = tuple(identity["execution"].get("execution_universe", PAIRS))
    if state["rule_hash"] != identity["rule_hash"] or state["execution_hash"] != identity["execution_hash"]:
        raise ValueError("rule/execution change requires a new strategy identity")
    if signal.get("strategy_id") != state["strategy_id"] or signal.get("rule_hash") != state["rule_hash"]:
        raise ValueError("signal strategy/rule hash does not match account")
    candles, timestamp = _validate_candles(candles_by_pair, observed_at_ms,
                                           bar_ms=bar_ms, allowed_pairs=allowed_pairs)
    state = copy.deepcopy(state)
    fingerprint = _hash(candles)
    previous = state["last_candle_ms"]
    if previous is not None and timestamp <= previous:
        if timestamp == previous and fingerprint != state["last_candle_fingerprint"]:
            raise ValueError("processed closed candle changed; refusing to rewrite evidence")
        if timestamp < previous:
            raise ValueError("out-of-order batch cannot create historical simulation fills")
        state["warmup"] = _warmup(signal, state["warmup"], allowed_pairs)
        return state, []
    if timestamp < max(session_boundary_ms, state["observed_boundary_ms"]):
        raise ValueError("historical warmup must not enter the execution path")
    if identity["execution"].get("risk_sizing_mode") == "entry_pair_atr":
        return _apply_pair_closed_batch(state, spec, candles, signal, observed_at_ms,
                                        session_boundary_ms, identity, timestamp, fingerprint,
                                        previous)
    events: list[dict] = []
    tier_provider = (_tier_snapshot_provider(spec)
                     if identity["execution"].get("liquidation_model") == "binance_tiered"
                     else None)
    strategy_id = state["strategy_id"]

    def event(kind: str, payload: dict) -> None:
        if identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"} and "evidence" in payload:
            payload = dict(payload, evidence=_audit_atr_evidence(payload["evidence"]))
        ordinal = len(events)
        event_id = _hash([strategy_id, timestamp, kind, ordinal, payload])
        events.append({"event_id": event_id, "strategy_id": strategy_id,
                       "event_type": kind, "candle_ms": timestamp,
                       "observed_at_ms": observed_at_ms, "rule_hash": state["rule_hash"],
                       "data_fingerprint": fingerprint, "payload": dict(payload, strategy_id=strategy_id)})

    def cancel(order: dict, reason: str, **evidence) -> None:
        event("order_cancelled", dict(order, status="cancelled", reason=reason,
                                       observed_at_ms=observed_at_ms, **evidence))

    def close_position(order: dict, price: float, *, liquidation: bool = False) -> None:
        pair = order["pair"]
        position = state["positions"].pop(pair, None)
        if position is None:
            cancel(order, "position_already_closed")
            return
        exit_fee_rate = identity["execution"].get("exit_fee_rate_per_side", fee_rate)
        fee = position["quantity"] * price * exit_fee_rate
        gross = position["direction"] * position["quantity"] * (price - position["entry_price"])
        liquidation_model = position.get("liquidation_model", DEFAULT_LIQUIDATION_MODEL)
        if liquidation and liquidation_model == "bankruptcy_price":
            # The bankruptcy-price formula makes the loss exactly the posted
            # margin. Do not return the margin to cash; the exit fee is still
            # charged on the forced notional execution.
            gross = -position["margin"]
        fees = position["entry_fee"] + fee
        net = gross - fees
        if liquidation and liquidation_model == "bankruptcy_price":
            state["cash"] -= fee
        else:
            state["cash"] += position["margin"] + gross - fee
        state["fees_paid"] += fee
        state["realized_pnl"] += net
        state["closed_trade_count"] += 1
        state["winning_trade_count"] += int(net > 0)
        filled = dict(order, status="filled", fill_price=price, quantity=position["quantity"],
                      fee=fee, observed_at_ms=observed_at_ms, fill_candle_ms=timestamp,
                      liquidation=liquidation,
                      liquidation_model=liquidation_model,
                      liquidation_tier=copy.deepcopy(position.get("liquidation_tier")),
                      **_tier_event_fields(position.get("liquidation_tier")),
                      fill_model=(order.get("fill_model", "intrabar_liquidation_price") if liquidation
                                  else order.get("fill_model", EXECUTION_MODEL["fill_model"])),
                      simulation_fill_model=True)
        if "risk_sizing" in position:
            filled.update(stop_level=position["stop_level"],
                          risk_sizing=copy.deepcopy(position["risk_sizing"]),
                          risk_sizing_mode=position.get("risk_sizing_mode", "entry_atr"))
            if position.get("risk_sizing_mode") == "structural":
                filled.update(_structural_audit_fields(position))
            if "entry_atr" in position:
                filled["entry_atr"] = position["entry_atr"]
            if "risk_stop_atr_mult" in position:
                filled["risk_stop_atr_mult"] = position["risk_stop_atr_mult"]
        elif position.get("stop_level") is not None:
            filled["stop_level"] = position["stop_level"]
        event("order_filled", filled)
        trade = {"trade_id": position["trade_id"], "strategy_id": strategy_id,
                 "pair": pair, "side": position["side"], "quantity": position["quantity"],
                 "margin": position["margin"], "leverage": position["leverage"],
                 "notional": position["quantity"] * position["entry_price"],
                 "entry_price": position["entry_price"], "exit_price": price,
                 "liquidation_price": position.get("liquidation_price") if liquidation else None,
                 "opened_candle_ms": position["opened_candle_ms"], "closed_candle_ms": timestamp,
                 "observed_at_ms": observed_at_ms, "gross_pnl": gross, "fees": fees,
                 "entry_fee": position["entry_fee"], "exit_fee": fee,
                 "net_pnl": net, "return_ratio": net / position["margin"],
                 "entry_order_id": position["paper_order_id"], "exit_order_id": order["paper_order_id"],
                 "group_id": position.get("group_id"),
                 "exchange_order_id": None, "exit_reason": order["reason"],
                 "funding": "unknown", "slippage": "unknown", "liquidation": liquidation,
                 "liquidation_model": liquidation_model,
                 "liquidation_tier": copy.deepcopy(position.get("liquidation_tier")),
                 **_tier_event_fields(position.get("liquidation_tier")),
                 "rule_hash": state["rule_hash"]}
        if "risk_sizing" in position:
            trade.update(stop_level=position["stop_level"],
                         risk_sizing=copy.deepcopy(position["risk_sizing"]),
                         risk_sizing_mode=position.get("risk_sizing_mode", "entry_atr"))
            if position.get("risk_sizing_mode") == "structural":
                trade.update(_structural_audit_fields(position))
            if "entry_atr" in position:
                trade["entry_atr"] = position["entry_atr"]
            if "risk_stop_atr_mult" in position:
                trade["risk_stop_atr_mult"] = position["risk_stop_atr_mult"]
        elif position.get("stop_level") is not None:
            trade["stop_level"] = position["stop_level"]
        event("trade_closed", trade)

    def liquidate(pair: str, position: dict, trigger_price: float, *, phase: str) -> None:
        liquidation_price = position["liquidation_price"]
        liquidation_order_id = _hash([strategy_id, timestamp, pair, "liquidation",
                                      position["trade_id"]])
        model = "open_bankruptcy_price" if phase == "next_open_bankruptcy" else "intrabar_liquidation_price"
        liquidation_order = {
            "order_id": liquidation_order_id,
            "paper_order_id": f"{timestamp}-{pair.split('/')[0]}-{strategy_id}-liq-{liquidation_order_id[:12]}",
            "exchange_order_id": None, "strategy_id": strategy_id, "pair": pair,
            "side": "sell" if position["direction"] == 1 else "buy",
            "direction": -position["direction"], "kind": "exit", "reason": "liquidation",
            "status": "forced", "signal_candle_ms": timestamp,
            "expected_fill_candle_ms": timestamp, "observed_at_ms": observed_at_ms,
            "fill_model": model, "data_fingerprint": fingerprint,
        }
        payload = {"pair": pair, "trade_id": position["trade_id"],
                   "side": position["side"], "quantity": position["quantity"],
                   "margin": position["margin"], "leverage": position["leverage"],
                   "liquidation_price": liquidation_price, "trigger_price": trigger_price,
                   "liquidation_model": position.get("liquidation_model",
                                                     DEFAULT_LIQUIDATION_MODEL),
                   "liquidation_tier": copy.deepcopy(position.get("liquidation_tier")),
                   **_tier_event_fields(position.get("liquidation_tier")),
                   "reason": "liquidation"}
        if identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"}:
            liquidation_order["liquidation_phase"] = phase
            payload["liquidation_phase"] = phase
        event("liquidation", payload)
        close_position(liquidation_order, liquidation_price, liquidation=True)

    fee_rate = identity["execution"]["fee_rate_per_side"]
    stop_mode = identity["execution"].get("stop_execution_mode", "close_confirmed")
    liquidation_model = identity["execution"].get("liquidation_model",
                                                  DEFAULT_LIQUIDATION_MODEL)
    open_prices = {pair: candle["open"] for pair, candle in candles.items()}
    liquidated_at_open = {}
    stopped_at_open: dict[str, str] = {}
    stopped_this_candle: dict[str, str] = {}
    if identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"}:
        # Bankruptcy is forced before a queued close can fill at a worse open.
        # A latest received open is current evidence even after a data gap;
        # pending discretionary orders still require continuity and freshness.
        for pair, position in list(state["positions"].items()):
            price = open_prices.get(pair)
            if price is None:
                continue
            bankrupt = ((position["direction"] == 1 and price <= position["liquidation_price"])
                        or (position["direction"] == -1 and price >= position["liquidation_price"]))
            if bankrupt:
                liquidated_at_open[pair] = position["trade_id"]
                liquidate(pair, position, price, phase="next_open_bankruptcy")

    def stop_out(pair: str, position: dict, trigger_price: float, *, phase: str,
                 fill_model: str) -> None:
        """Close a configured intrabar stop using only this candle's OHLC.

        The candle path is unknown.  A same-candle stop/target collision is
        therefore resolved in favour of the stop before strategy exits are
        considered.  A gap through the stop is filled at the candle open.
        """
        stop_order_id = _hash([strategy_id, timestamp, pair, "intrabar_stop",
                               position["trade_id"], phase])
        order = {
            "order_id": stop_order_id,
            "paper_order_id": f"{timestamp}-{pair.split('/')[0]}-{strategy_id}-stop-{stop_order_id[:12]}",
            "exchange_order_id": None, "strategy_id": strategy_id, "pair": pair,
            "side": "sell" if position["direction"] == 1 else "buy",
            "direction": -position["direction"], "kind": "exit",
            "reason": "stop_loss_intrabar", "status": "forced",
            "signal_candle_ms": timestamp, "expected_fill_candle_ms": timestamp,
            "observed_at_ms": observed_at_ms, "fill_model": fill_model,
            "stop_level": position.get("stop_level"), "stop_phase": phase,
            "trigger_price": trigger_price,
        }
        close_position(order, trigger_price)

    # A stop variant is an opt-in execution contract for new accounts.  Check
    # an overnight gap before queued orders, so a pending signal cannot fill a
    # position that was already stopped at the current open.
    if stop_mode == "intrabar":
        for pair, position in list(state["positions"].items()):
            stop_level = position.get("stop_level")
            open_price = open_prices.get(pair)
            if stop_level is None or open_price is None:
                continue
            gap = ((position["direction"] == 1 and open_price <= stop_level)
                   or (position["direction"] == -1 and open_price >= stop_level))
            if gap:
                stopped_at_open[pair] = position["trade_id"]
                stopped_this_candle[pair] = position["trade_id"]
                stop_out(pair, position, open_price, phase="next_open_stop_gap",
                         fill_model="execution_open_stop_gap")

        # Evaluate the current candle's adverse extreme before any queued
        # strategy exit can fill at its open.  OHLC does not reveal path, so a
        # touched stop wins over a same-candle target or reversal request.
        for pair, position in list(state["positions"].items()):
            stop_level = position.get("stop_level")
            candle = candles.get(pair)
            if (stop_level is None or candle is None
                    or position.get("opened_candle_ms") >= timestamp):
                continue
            touched = ((position["direction"] == 1 and candle["low"] <= stop_level)
                       or (position["direction"] == -1 and candle["high"] >= stop_level))
            if touched:
                stopped_this_candle[pair] = position["trade_id"]
                stop_out(pair, position, stop_level, phase="intrabar_extreme",
                         fill_model="intrabar_stop_level")
    # Mark every leg to the same next-open prices before calculating capital.
    _mark(state, open_prices)
    pending = state["pending_orders"]
    state["pending_orders"] = []
    grouped: dict[str, list[dict]] = {}
    for order in pending:
        if order["pair"] in stopped_this_candle:
            cancel(order, "superseded_by_open_stop",
                   superseded_exit_reason=order.get("reason"),
                   stopped_trade_id=stopped_this_candle[order["pair"]])
            continue
        if order["kind"] == "exit" and order["pair"] in liquidated_at_open:
            cancel(order, "superseded_by_open_liquidation", superseded_exit_reason=order["reason"],
                   liquidated_trade_id=liquidated_at_open[order["pair"]])
            continue
        grouped.setdefault(order.get("group_id") or order["order_id"], []).append(order)
    fresh = observed_at_ms - (timestamp + bar_ms) <= identity["execution"]["max_decision_lag_ms"]
    eligible_groups = []
    for orders in grouped.values():
        reason = None
        if any(order["signal_candle_ms"] < session_boundary_ms for order in orders):
            reason = "restart_cancel"
        elif previous is None or timestamp != previous + bar_ms:
            reason = "gap_cancel"
        elif any(order["expected_fill_candle_ms"] != timestamp for order in orders):
            reason = "missed_fill_bar"
        elif any(order["pair"] not in candles for order in orders):
            reason = "atomic_leg_missing" if orders[0].get("atomic") else "fill_bar_missing"
        elif not fresh:
            reason = "stale_closed_bar"
        if reason:
            for order in orders:
                cancel(order, reason)
            continue
        eligible_groups.append(orders)
    # Every risk-reducing order at this same open releases its capital before
    # any new entry is assessed, including non-atomic switches between pairs.
    for orders in eligible_groups:
        for order in orders:
            if order["kind"] == "exit":
                close_position(order, open_prices[order["pair"]])
    # A single candle can contain several independent entry groups.  For the
    # opt-in regular-account contract, reserve one shared margin budget before
    # sizing any group so the planned stop-plus-fee loss cannot exceed the
    # account cap in aggregate.  ATR/structural/pair modes are rejected by
    # execution_identity until their heterogeneous stop plans have a separate
    # portfolio allocation contract.
    aggregate_unit_margin = None
    if identity["execution"].get("aggregate_risk_cap"):
        aggregate_weights = []
        for group_orders in eligible_groups:
            group_entries = [item for item in group_orders if item["kind"] == "entry"]
            if not group_entries:
                continue
            group_weights = [min(1.0, max(0.0, item.get("size_multiplier", 1.0)))
                             for item in group_entries]
            if group_orders[0].get("atomic"):
                group_weights = [min(group_weights)] * len(group_weights)
            aggregate_weights.extend(group_weights)
        total_weight = sum(aggregate_weights)
        if total_weight > 0:
            leverage = identity["execution"]["leverage"]
            risk_denominator = identity["execution"]["risk_stop_pct"] + identity["execution"]["risk_round_trip_fee"]
            aggregate_unit_margin = (
                identity["execution"]["max_loss_per_trade_usdt"]
                / (leverage * risk_denominator * total_weight)
            )
    for orders in eligible_groups:
        entries = [order for order in orders if order["kind"] == "entry"]
        if not entries:
            continue
        risk_mode = identity["execution"].get("risk_sizing_mode")
        atr_sizing = risk_mode == "entry_atr"
        structural_sizing = risk_mode == "structural"
        blocked = ("execution_disabled" if identity["execution"].get("execution_enabled") is False
                   else "atomic_structural_stop_policy_unsupported"
                   if structural_sizing and orders[0].get("atomic")
                   else "atomic_atr_stop_policy_unsupported" if atr_sizing and orders[0].get("atomic")
                   else None)
        if blocked:
            for order in entries:
                event("order_rejected", dict(order, status="rejected", reason=blocked,
                      blocked_execution_reason=identity["execution"].get("blocked_execution_reason")))
            continue
        plans = []
        if atr_sizing or structural_sizing:
            valid_entries = []
            for order in entries:
                price = open_prices[order["pair"]]
                pair_model = _pair_execution_model(identity["execution"], order["pair"])
                plan = (_entry_atr_plan(order, price, pair_model)
                        if atr_sizing else
                        _structural_stop_plan(order, price, pair_model))
                if plan is None:
                    rejected = dict(order, evidence=_audit_atr_evidence(order.get("evidence")),
                                    status="rejected", reason=(
                                        "entry_atr_unavailable_or_invalid" if atr_sizing
                                        else "structural_stop_unavailable_or_invalid"))
                    event("order_rejected", rejected)
                else:
                    valid_entries.append(order)
                    plans.append(plan)
            entries = valid_entries
            if not entries:
                continue
        valuation = _mark(state, open_prices)
        budget = identity["execution"]["target_exposure"] * valuation["equity"]
        # Convention A: target exposure is posted margin. Leverage expands
        # notional but must not consume the margin budget a second time.
        remaining = budget - valuation["margin_used"]
        slots = identity["execution"]["max_positions"] - len(state["positions"])
        ready = set(candles) == set(allowed_pairs)
        if not ready or remaining <= 0 or slots < len(entries) or state["cash"] <= 0:
            for order in entries:
                event("order_rejected", dict(order, status="rejected", observed_at_ms=observed_at_ms,
                      reason="entry_data_missing" if not ready else "account_budget_exhausted"))
            continue
        leverage = identity["execution"]["leverage"]
        leverages = [_matrix_leverage(identity["execution"], order["pair"])
                     for order in entries]
        # The 30% target is posted margin, per the selected leverage
        # convention. Entry fees are an additional cash cost charged on
        # leveraged notional; only the available cash cap reserves them here.
        weights = [min(1.0, max(0.0, order.get("size_multiplier", 1.0))) for order in entries]
        if orders[0].get("atomic"):
            weights = [min(weights)] * len(weights)
        # The configured risk budget limits the planned stop plus modeled
        # round-trip fee. Exposure, slots and cash remain additional caps.
        cash_units = [state["cash"] / ((1 + lev * fee_rate) * max(1, sum(weights)))
                      for lev in leverages]
        if atr_sizing:
            amounts = [min(remaining / slots, plan["risk_cap_notional"] / lev, cash_unit) * weight
                       for plan, lev, cash_unit, weight in zip(plans, leverages, cash_units, weights, strict=True)]
        elif structural_sizing:
            amounts = [(
                plan.get("notional_adjusted_for_safety", plan["frozen_notional"])
                / lev * weight
                if identity["execution"].get("notional_policy") == "dual_limit" else
                plan["frozen_quantity"] * open_prices[order["pair"]] / lev * weight
            ) for plan, order, lev, weight in zip(plans, entries, leverages, weights, strict=True)]
            if any(amount > min(remaining / slots, cash_unit)
                   for amount, cash_unit in zip(amounts, cash_units, strict=True)):
                for order in entries:
                    event("order_rejected", dict(order, status="rejected",
                          reason="structural_frozen_notional_exceeds_budget"))
                continue
        else:
            risk_caps = [identity["execution"]["max_loss_per_trade_usdt"] / (
                lev * (identity["execution"]["risk_stop_pct"]
                       + identity["execution"]["risk_round_trip_fee"]))
                         for lev in leverages]
            limits = [remaining / slots]
            if aggregate_unit_margin is not None:
                limits.append(aggregate_unit_margin)
            unit = min(limits)
            amounts = [min(unit, risk_cap, cash_unit) * weight
                       for risk_cap, cash_unit, weight in zip(risk_caps, cash_units, weights, strict=True)]
        if any(amount <= 0 for amount in amounts):
            for order in entries:
                event("order_rejected", dict(order, status="rejected", reason="zero_sizing"))
            continue

        # Validate each order group against the exchange maintenance tier
        # before touching cash, fees, or positions. Atomic groups are rejected
        # together; independent non-atomic orders are assessed separately.
        tiered_entries = {}
        if liquidation_model == "binance_tiered":
            # Only matrix/frozen-snapshot contracts require a provider at
            # order time. Scalar legacy diagnostics use the static table in
            # _tiered_liquidation_price when no provider is available.
            provider_required = bool(
                identity["execution"].get("leverage_by_symbol")
                or identity["execution"].get("tier_snapshot_hash")
            )
            provider_issue = (_tier_provider_issue(
                tier_provider, identity["execution"],
                tuple(order["pair"] for order in entries))
                              if provider_required else None)
            if provider_issue is not None:
                for order in entries:
                    event("order_rejected", dict(order, status="rejected",
                          reason="tier_snapshot_unavailable",
                          group_rejection_reason=provider_issue,
                          liquidation_model=liquidation_model,
                          tier_snapshot_hash=identity["execution"].get("tier_snapshot_hash"),
                          tier_snapshot_issue=provider_issue))
                continue
            for index, (order, margin, entry_leverage) in enumerate(
                    zip(entries, amounts, leverages, strict=True)):
                pair, direction, price = order["pair"], order["direction"], open_prices[order["pair"]]
                quantity = _entry_quantity(
                    margin, entry_leverage, price, weights[index],
                    structural_sizing=structural_sizing,
                    plan=plans[index] if structural_sizing else None,
                    dual_limit=identity["execution"].get("notional_policy") == "dual_limit")
                notional = quantity * price
                if tier_provider is None:
                    liquidation_price, liquidation_evidence = _tiered_liquidation_price(
                        pair, price, direction, entry_leverage, notional)
                else:
                    liquidation_price, liquidation_evidence = _tiered_liquidation_price(
                        pair, price, direction, entry_leverage, notional, tier_provider)
                tiered_entries[order["order_id"]] = {
                    "liquidation_price": liquidation_price,
                    "liquidation_evidence": liquidation_evidence,
                }
            tier_rejections = [
                entry for entry in tiered_entries.values()
                if entry["liquidation_evidence"].get("tier_rejection_reason")
            ]
            if tier_rejections:
                if not orders[0].get("atomic"):
                    # Independent entries are assessed separately. A rejected
                    # leg must not turn a valid sibling into a group rejection.
                    accepted_entries = []
                    accepted_amounts = []
                    accepted_leverages = []
                    accepted_weights = []
                    accepted_plans = []
                    for index, order in enumerate(entries):
                        audit = tiered_entries[order["order_id"]]
                        reason = audit["liquidation_evidence"].get("tier_rejection_reason")
                        if reason:
                            event("order_rejected", dict(
                                order, status="rejected", reason=reason,
                                group_rejection_reason=reason,
                                liquidation_model=liquidation_model,
                                liquidation_tier=audit["liquidation_evidence"],
                                **_tier_event_fields(audit["liquidation_evidence"]),
                            ))
                            continue
                        accepted_entries.append(order)
                        accepted_amounts.append(amounts[index])
                        accepted_leverages.append(leverages[index])
                        accepted_weights.append(weights[index])
                        if structural_sizing:
                            accepted_plans.append(plans[index])
                    entries = accepted_entries
                    amounts = accepted_amounts
                    leverages = accepted_leverages
                    weights = accepted_weights
                    if structural_sizing:
                        plans = accepted_plans
                    if not entries:
                        continue
                else:
                    group_reason = next(
                        entry["liquidation_evidence"]["tier_rejection_reason"]
                        for entry in tiered_entries.values()
                        if entry["liquidation_evidence"].get("tier_rejection_reason")
                    )
                    for order in entries:
                        audit = tiered_entries[order["order_id"]]
                        event("order_rejected", dict(
                            order, status="rejected", reason=group_reason,
                            group_rejection_reason=group_reason,
                            liquidation_model=liquidation_model,
                            liquidation_tier=audit["liquidation_evidence"],
                            **_tier_event_fields(audit["liquidation_evidence"]),
                        ))
                    continue

        for index, (order, margin, entry_leverage) in enumerate(
                zip(entries, amounts, leverages, strict=True)):
            pair, direction, price = order["pair"], order["direction"], open_prices[order["pair"]]
            if pair in state["positions"]:
                raise ValueError("pending entry would overwrite an existing position")
            leverage = entry_leverage
            fee = margin * leverage * fee_rate
            quantity = _entry_quantity(
                margin, leverage, price, weights[index],
                structural_sizing=structural_sizing,
                plan=plans[index] if structural_sizing else None,
                dual_limit=identity["execution"].get("notional_policy") == "dual_limit")
            notional = quantity * price
            liquidation_price = price * (1 - direction / leverage)
            liquidation_evidence = None
            if liquidation_model == "binance_tiered":
                tiered = tiered_entries[order["order_id"]]
                liquidation_price = tiered["liquidation_price"]
                liquidation_evidence = tiered["liquidation_evidence"]
            state["cash"] -= margin + fee
            state["fees_paid"] += fee
            position = {"strategy_id": strategy_id, "pair": pair, "direction": direction,
                        "side": "long" if direction == 1 else "short", "quantity": quantity,
                        "leverage": leverage, "notional": notional,
                        "entry_price": price, "mark_price": price, "margin": margin,
                        "liquidation_price": liquidation_price,
                        "liquidation_model": liquidation_model,
                        "liquidation_tier": copy.deepcopy(liquidation_evidence),
                        "opened_candle_ms": timestamp, "entry_fee": fee,
                        "entry_evidence": copy.deepcopy(order.get("evidence", {})),
                        "entry_atr": order.get("evidence", {}).get("atr"),
                        "group_id": order.get("group_id"),
                        "paper_order_id": order["paper_order_id"], "exchange_order_id": None,
                        "trade_id": "trade-" + order["order_id"], "unrealized_pnl": 0.0}
            if stop_mode == "intrabar" and not atr_sizing and not structural_sizing:
                position["stop_level"] = price * (1 - direction * identity["execution"]["risk_stop_pct"])
            risk_payload = {}
            if atr_sizing or structural_sizing:
                plan = dict(plans[index], actual_notional=notional,
                            planned_loss_usdt=notional * (plans[index]["stop_distance_pct"]
                                                         + plans[index]["round_trip_fee"]))
                if structural_sizing:
                    frozen_reference = plan["frozen_notional"] * weights[index]
                    plan.update(
                        actual_notional_at_fill=notional,
                        notional_drift=notional - frozen_reference,
                        notional_drift_ratio=(notional / frozen_reference - 1
                                              if frozen_reference else None),
                    )
                risk_payload = {"stop_level": plan["stop_level"], "risk_sizing": plan,
                                "risk_sizing_mode": risk_mode}
                if atr_sizing:
                    risk_payload.update(entry_atr=plan["entry_atr"],
                                        risk_stop_atr_mult=plan["risk_stop_atr_mult"])
                elif structural_sizing:
                    risk_payload.update(_structural_audit_fields(plan))
                position.update(copy.deepcopy(risk_payload))
            elif stop_mode == "intrabar" and not structural_sizing:
                position["stop_level"] = price * (1 - direction * identity["execution"]["risk_stop_pct"])
            state["positions"][pair] = position
            liquidation_payload = ({"liquidation_model": liquidation_model,
                                    "liquidation_tier": liquidation_evidence,
                                    **_tier_event_fields(liquidation_evidence)}
                                   if liquidation_evidence is not None else
                                   {"liquidation_model": liquidation_model})
            event("order_filled", dict(order, status="filled", fill_price=price, quantity=quantity,
                  margin=margin, leverage=leverage, notional=notional,
                  liquidation_price=liquidation_price, fee=fee, observed_at_ms=observed_at_ms,
                  fill_candle_ms=timestamp, **liquidation_payload,
                  fill_model=EXECUTION_MODEL["fill_model"], simulation_fill_model=True, **risk_payload))
            event("position_opened", position)

    # Entries are filled at this candle's open.  Their remaining OHLC range
    # must still be eligible to trigger the opt-in intrabar stop before the
    # generic liquidation check below.  This also makes the conservative
    # same-candle stop precedence explicit for a newly opened position.
    if stop_mode == "intrabar":
        for pair, position in list(state["positions"].items()):
            if position.get("opened_candle_ms") != timestamp:
                continue
            stop_level = position.get("stop_level")
            candle = candles.get(pair)
            if stop_level is None or candle is None:
                continue
            touched = ((position["direction"] == 1 and candle["low"] <= stop_level)
                       or (position["direction"] == -1 and candle["high"] >= stop_level))
            if touched:
                stopped_this_candle[pair] = position["trade_id"]
                stop_out(pair, position, stop_level, phase="intrabar_extreme",
                         fill_model="intrabar_stop_level")

    # A liquidation is an exchange-forced exit and is the only execution path
    # allowed to use intrabar high/low. Check after next-open fills so a newly
    # opened position is exposed to the full current candle as it would be in
    # the market; regular strategy exits remain close-confirmed next-open orders.
    for pair, position in list(state["positions"].items()):
        candle = candles.get(pair)
        if candle is None:
            continue
        liquidation_price = position["liquidation_price"]
        triggered = ((position["direction"] == 1 and candle["low"] <= liquidation_price)
                     or (position["direction"] == -1 and candle["high"] >= liquidation_price))
        if not triggered:
            continue
        liquidate(pair, position,
                  candle["low"] if position["direction"] == 1 else candle["high"],
                  phase="intrabar_after_next_open_fills")

    close_prices = {pair: candle["close"] for pair, candle in candles.items()}
    valuation = _mark(state, close_prices)
    state["warmup"] = _warmup(signal, state["warmup"], allowed_pairs)
    state["status"] = ("execution_blocked" if identity["execution"].get("execution_enabled") is False
                       else "running" if signal.get("ready") else "warming_up")
    group = signal.get("group") or {}
    atomic = bool(group.get("atomic"))
    group_legs = group.get("legs", list(signal.get("signals", {})))
    targets = signal.get("signals", {})
    if atomic and (set(group_legs) != set(allowed_pairs)
                   or any(pair not in targets for pair in group_legs)):
        raise ValueError("atomic signal requires both explicit legs for every execution leg")
    decisions = []
    for pair in allowed_pairs:
        info = targets.get(pair)
        if info is None:
            continue
        target = info.get("target_side")
        if target is not None and (isinstance(target, bool) or target not in (-1, 0, 1)):
            raise ValueError("target_side must be -1/0/1/null")
        signal_time = info.get("candle_utc", timestamp)
        if signal_time is not None and _ms(signal_time) != timestamp:
            raise ValueError("signal evidence timestamp does not match closed bar")
        multiplier = _number(info.get("size_multiplier", 1), "size_multiplier")
        if not 0 <= multiplier <= 1:
            raise ValueError("size_multiplier must be in [0,1]")
        evidence = info.get("evidence", {})
        decisions.append({"pair": pair, "target_side": target, "reason": info.get("reason", "signal"),
                          "evidence": (_audit_atr_evidence(evidence) if identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"}
                                       else copy.deepcopy(evidence)),
                          "size_multiplier": multiplier})
    if atomic:
        sides = [decision["target_side"] for decision in decisions]
        if sides not in ([None, None], [0, 0], [-1, 1], [1, -1]):
            raise ValueError("atomic pair targets must hold/close both legs or take opposite directions")
        if len(state["positions"]) not in (0, 2) and sides != [0, 0]:
            raise ValueError("atomic pair account has an incomplete hedge; refusing single-leg decisions")
    fingerprint_signal = signal
    if identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"}:
        fingerprint_signal = copy.deepcopy(signal)
        for info in fingerprint_signal.get("signals", {}).values():
            if "evidence" in info:
                info["evidence"] = _audit_atr_evidence(info["evidence"])
    event("decision", {"ready": bool(signal.get("ready")), "warmup": state["warmup"],
                       "signals": decisions, "group": group or None,
                       "signal_fingerprint": _hash(fingerprint_signal)})
    entry_allowed = bool(signal.get("ready")) and set(candles) == set(allowed_pairs) and fresh
    group_id = _hash([strategy_id, timestamp, "atomic"]) if atomic else None
    for decision in decisions:
        pair, target = decision["pair"], decision["target_side"]
        if target is None:
            continue
        existing = state["positions"].get(pair)
        old_direction = existing["direction"] if existing else 0
        if target == old_direction:
            continue
        intents = []
        if existing:
            intents.append(("exit", old_direction))
        if target:
            denied = None
            if identity["execution"].get("execution_enabled") is False:
                denied = "execution_disabled"
            elif identity["execution"].get("risk_sizing_mode") in {"entry_atr", "structural"}:
                if atomic:
                    denied = ("atomic_atr_stop_policy_unsupported"
                              if identity["execution"].get("risk_sizing_mode") == "entry_atr"
                              else "atomic_structural_stop_policy_unsupported")
                elif (identity["execution"].get("risk_sizing_mode") == "entry_atr"
                      and _entry_atr(decision["evidence"]) is None):
                    denied = "entry_atr_unavailable_or_invalid"
            elif pair in stopped_this_candle:
                denied = "intrabar_stop_precedence"
            if denied:
                event("entry_denied", dict(decision, reason=denied,
                      blocked_execution_reason=identity["execution"].get("blocked_execution_reason")))
            elif entry_allowed:
                intents.append(("entry", target))
            else:
                event("entry_denied", dict(decision, reason="warmup_or_stale_or_missing_data"))
        for kind, direction in intents:
            order_id = _hash([strategy_id, timestamp, pair, kind, direction])
            paper_order_id = f"{timestamp}-{pair.split('/')[0]}-{strategy_id}-{order_id[:12]}"
            order = dict(decision, order_id=order_id, paper_order_id=paper_order_id,
                         exchange_order_id=None, strategy_id=strategy_id, side="long" if direction == 1 else "short",
                         direction=direction, kind=kind, status="pending", signal_candle_ms=timestamp,
                         expected_fill_candle_ms=timestamp + bar_ms, observed_at_ms=observed_at_ms,
                         signal_observed_at_ms=observed_at_ms,
                         group_id=group_id, atomic=atomic, rule_hash=state["rule_hash"],
                         data_fingerprint=fingerprint, fill_model=EXECUTION_MODEL["fill_model"],
                         buy_sell="buy" if (kind == "entry") == (direction == 1) else "sell")
            state["pending_orders"].append(order)
            event("order_submitted", order)
    valuation = _mark(state)
    state["peak_equity"] = max(state["peak_equity"], valuation["equity"])
    drawdown = 1 - valuation["equity"] / state["peak_equity"]
    state["max_drawdown_ratio"] = max(state["max_drawdown_ratio"], drawdown)
    state["last_candle_ms"] = timestamp
    state["last_candle_fingerprint"] = fingerprint
    state["last_observed_at_ms"] = observed_at_ms
    event("equity_snapshot", dict(valuation, timestamp=timestamp, observed_at_ms=observed_at_ms,
          cash=state["cash"], realized_pnl=state["realized_pnl"], fees_paid=state["fees_paid"],
          open_position_count=len(state["positions"])))
    # Fail closed, atomically rolling back if capital accounting is corrupted.
    expected_equity = (identity["execution"]["initial_capital"] + state["realized_pnl"]
                       + valuation["unrealized_pnl"] - valuation["open_entry_fees"])
    if (not math.isfinite(valuation["equity"]) or not math.isfinite(state["cash"])
            or state["cash"] < -1e-7 or abs(expected_equity - valuation["equity"]) > 1e-6):
        raise ValueError("invalid account capital; refusing to commit simulation batch")
    return state, events


def _pair_entry_plan(orders: list[dict], prices: dict, model: dict) -> dict | None:
    """Freeze one portfolio risk plan, normalized by both actual entry opens."""
    try:
        if len(orders) != 2 or len({order["pair"] for order in orders}) != 2:
            return None
        evidence = orders[0].get("evidence")
        shared = ("pair_group", "pair_legs", "pair_sides", "pair_atr_inputs", "pair_atr_window",
                  "pair_entry_reference_prices", "pair_coefficients", "pair_entry_rho")
        if (not isinstance(evidence, dict)
                or any(not isinstance(order.get("evidence"), dict)
                       or any(order["evidence"].get(key) != evidence.get(key) for key in shared)
                       for order in orders)):
            return None
        legs, sides = evidence["pair_legs"], evidence["pair_sides"]
        if (len(legs) != 2 or len(set(legs)) != 2 or set(legs) != {order["pair"] for order in orders}
                or sides not in ([1, -1], [-1, 1])
                or [next(order["direction"] for order in orders if order["pair"] == pair)
                    for pair in legs] != sides
                or not isinstance(evidence["pair_group"], str) or not evidence["pair_group"]):
            return None
        if (evidence["pair_atr_window"] != model["pair_atr_window"]
                or evidence.get("risk_stop_atr_mult", model["risk_stop_atr_mult"]) != model["risk_stop_atr_mult"]):
            return None
        from core.research.strategies.strategy_pair_signals import compute_pair_atr_return

        entry_prices = {pair: prices[pair] for pair in legs}
        if any(_ms(row["timestamp"]) > orders[0]["signal_candle_ms"]
               for pair in legs for row in evidence["pair_atr_inputs"][pair]):
            return None
        atr = _number(compute_pair_atr_return(evidence["pair_atr_inputs"], legs, sides,
                                              entry_prices, evidence["pair_atr_window"]),
                      "entry_pair_atr_return", positive=True)
        k = model["risk_stop_atr_mult"]
        denominator = k * atr + model["risk_round_trip_fee"]
        cap = _number(model["max_loss_per_trade_usdt"] / denominator,
                      "pair_risk_cap_notional", positive=True)
        return {"mode": "entry_pair_atr", "pair_group": evidence["pair_group"],
                "pair_legs": list(legs), "pair_sides": list(sides),
                "pair_entry_prices": entry_prices, "entry_pair_atr_return": atr,
                "pair_entry_reference_prices": copy.deepcopy(evidence["pair_entry_reference_prices"]),
                "entry_pair_coefficients": copy.deepcopy(evidence.get("pair_coefficients")),
                "pair_entry_rho": evidence.get("pair_entry_rho"),
                "risk_stop_atr_mult": k, "stop_distance_pct": k * atr,
                "max_loss_per_trade_usdt": model["max_loss_per_trade_usdt"],
                "round_trip_fee": model["risk_round_trip_fee"],
                "risk_cap_notional_per_leg": cap,
                "atr_signal_candle_ms": orders[0]["signal_candle_ms"],
                "limit_basis": "planned_pair_stop_and_fee_only"}
    except (KeyError, TypeError, ValueError, OverflowError, StopIteration):
        return None


def _apply_pair_closed_batch(state: dict, spec: dict, candles: dict, signal: dict,
                             observed_at_ms: int, session_boundary_ms: int,
                             identity: dict, timestamp: int, fingerprint: str,
                             previous: int | None) -> tuple[dict, list[dict]]:
    """New pair contract only; the frozen legacy transition is left intact.

    Intrabar OHLC cannot identify the instant of liquidation. An unaffected
    peer therefore closes at its direction-adverse bar extreme, an explicit
    conservative paper bound rather than an invented synchronized market fill.
    """
    model, strategy_id = identity["execution"], state["strategy_id"]
    allowed_pairs, bar_ms = tuple(model["execution_universe"]), model["bar_ms"]
    fee_rate = model["fee_rate_per_side"]
    exit_fee_rate = model.get("exit_fee_rate_per_side", fee_rate)
    leverage = model["leverage"]
    matrix_mode = bool(model.get("leverage_by_symbol"))
    tier_provider = (_tier_snapshot_provider(spec)
                     if model.get("liquidation_model") == "binance_tiered"
                     else None)
    liquidation_model = model.get("liquidation_model", DEFAULT_LIQUIDATION_MODEL)
    events: list[dict] = []

    def event(kind: str, payload: dict) -> None:
        payload = copy.deepcopy(payload)
        if "evidence" in payload:
            payload["evidence"] = _audit_atr_evidence(payload["evidence"])
        event_id = _hash([strategy_id, timestamp, kind, len(events), payload])
        events.append({"event_id": event_id, "strategy_id": strategy_id,
                       "event_type": kind, "candle_ms": timestamp,
                       "observed_at_ms": observed_at_ms, "rule_hash": state["rule_hash"],
                       "data_fingerprint": fingerprint,
                       "payload": dict(payload, strategy_id=strategy_id)})

    def cancel(order: dict, reason: str) -> None:
        event("order_cancelled", dict(order, status="cancelled", reason=reason,
                                       observed_at_ms=observed_at_ms))

    def positions_valid() -> bool:
        values = list(state["positions"].values())
        if not values:
            return True
        if len(values) != 2:
            return False
        first = values[0]
        common = ("group_id", "pair_group", "pair_legs", "pair_sides", "pair_entry_prices",
                  "entry_pair_atr_return", "opened_candle_ms", "risk_stop_atr_mult")
        notionals = [value["quantity"] * value["entry_price"] for value in values]
        return (bool(first.get("group_id")) and bool(first.get("pair_group"))
                and set(first.get("pair_legs", [])) == set(state["positions"])
                and first.get("pair_sides") in ([1, -1], [-1, 1])
                and all(value.get(key) == first.get(key) for value in values for key in common)
                and all(math.isfinite(notional) and notional > 0 for notional in notionals)
                and math.isclose(notionals[0], notionals[1], rel_tol=1e-10, abs_tol=1e-8)
                and all(math.isclose(value.get("entry_notional", notional), notional,
                                     rel_tol=1e-10, abs_tol=1e-8)
                        for value, notional in zip(values, notionals, strict=True))
                and [state["positions"][pair]["direction"] for pair in first["pair_legs"]]
                    == first["pair_sides"])

    if not positions_valid():
        raise ValueError("atomic pair position metadata is inconsistent; refusing unhedged fills")
    if state["positions"] and any(pair not in candles for pair in state["positions"]):
        # Accepting a partial risk bar would advance the immutable fingerprint
        # and reject its matching late peer as a revision. The caller must keep
        # the original state and wait for both marks at this same timestamp.
        raise ValueError("active atomic pair requires both synchronized candles; defer until matching peer arrives")

    def close_pair(orders: list[dict], prices: dict, *, triggered: set[str] | None = None,
                   phase: str | None = None) -> None:
        positions = list(state["positions"].values())
        if not positions:
            for order in orders:
                cancel(order, "position_already_closed")
            return
        if set(prices) != set(state["positions"]):
            raise ValueError("atomic pair close requires both synchronized legs")
        triggered = triggered or set()
        trades = []
        for position in positions:
            pair = position["pair"]
            order = next(item for item in orders if item["pair"] == pair)
            price = prices[pair]
            liquidation = pair in triggered
            fee = position["quantity"] * price * exit_fee_rate
            liquidation_model = position.get("liquidation_model", DEFAULT_LIQUIDATION_MODEL)
            gross = position["direction"] * position["quantity"] * (
                price - position["entry_price"])
            if liquidation and liquidation_model == "bankruptcy_price":
                # Preserve the historical bankruptcy-price contract only for
                # legacy accounts. Tiered positions settle at their modeled
                # liquidation fill and therefore retain price-derived PnL.
                gross = -position["margin"]
            fees = position["entry_fee"] + fee
            net = gross - fees
            if liquidation and liquidation_model == "bankruptcy_price":
                state["cash"] -= fee
            else:
                state["cash"] += position["margin"] + gross - fee
            state["fees_paid"] += fee
            state["realized_pnl"] += net
            fill_model = order.get("fill_model", EXECUTION_MODEL["fill_model"])
            event("order_filled", dict(order, status="filled", fill_price=price,
                  quantity=position["quantity"], fee=fee, fill_candle_ms=timestamp,
                  observed_at_ms=observed_at_ms, liquidation=liquidation,
                  margin=position["margin"], leverage=position["leverage"],
                  notional=position["quantity"] * position["entry_price"],
                  liquidation_price=position.get("liquidation_price") if liquidation else None,
                  liquidation_model=liquidation_model,
                  liquidation_tier=copy.deepcopy(position.get("liquidation_tier")),
                  **_tier_event_fields(position.get("liquidation_tier")),
                  fill_model=fill_model, simulation_fill_model=True,
                  risk_sizing=position["risk_sizing"], pair_group=position["pair_group"]))
            trade = {"trade_id": position["trade_id"], "pair": pair, "side": position["side"],
                     "quantity": position["quantity"], "margin": position["margin"],
                     "leverage": position["leverage"], "notional": position["quantity"] * position["entry_price"],
                     "entry_price": position["entry_price"], "exit_price": price,
                     "opened_candle_ms": position["opened_candle_ms"], "closed_candle_ms": timestamp,
                     "observed_at_ms": observed_at_ms, "gross_pnl": gross, "fees": fees,
                     "entry_fee": position["entry_fee"], "exit_fee": fee,
                     "net_pnl": net, "return_ratio": net / position["margin"],
                     "entry_order_id": position["paper_order_id"], "exit_order_id": order["paper_order_id"],
                     "group_id": position["group_id"], "pair_group": position["pair_group"],
                     "exchange_order_id": None, "exit_reason": order["reason"],
                     "funding": "unknown", "slippage": "unknown", "liquidation": liquidation,
                     "liquidation_model": liquidation_model,
                     "liquidation_tier": copy.deepcopy(position.get("liquidation_tier")),
                     **_tier_event_fields(position.get("liquidation_tier")),
                     "liquidation_phase": phase, "fill_model": fill_model,
                     "risk_sizing": copy.deepcopy(position["risk_sizing"]),
                     "sample_unit": "pair_leg_audit_only", "rule_hash": state["rule_hash"]}
            if liquidation:
                event("liquidation", {"pair": pair, "trade_id": position["trade_id"],
                      "liquidation_price": price, "margin": position["margin"],
                      "leverage": position["leverage"],
                      "liquidation_model": liquidation_model,
                      "liquidation_tier": copy.deepcopy(position.get("liquidation_tier")),
                      **_tier_event_fields(position.get("liquidation_tier")),
                      "liquidation_phase": phase, "pair_group": position["pair_group"]})
            event("trade_closed", trade)
            trades.append(trade)
        net, gross, fees = (sum(trade[key] for trade in trades)
                            for key in ("net_pnl", "gross_pnl", "fees"))
        first = positions[0]
        state["closed_trade_count"] += 1
        state["winning_trade_count"] += int(net > 0)
        state["positions"] = {}
        event("pair_trade_closed", {"trade_id": "pair-trade-" + first["group_id"],
              "pair_group": first["pair_group"], "pair_legs": first["pair_legs"],
              "group_id": first["group_id"], "opened_candle_ms": first["opened_candle_ms"],
              "closed_candle_ms": timestamp, "observed_at_ms": observed_at_ms,
              "gross_pnl": gross, "fees": fees, "net_pnl": net,
              "margin": sum(position["margin"] for position in positions),
              "return_ratio": net / sum(position["margin"] for position in positions),
              "exit_reason": orders[0]["reason"], "liquidation": bool(triggered),
              "liquidation_phase": phase, "sample_unit": "completed_atomic_pair",
              "legs": trades, "risk_sizing": first["risk_sizing"],
              "liquidation_models": [trade.get("liquidation_model") for trade in trades],
              "tier_evidence": [
                  {key: copy.deepcopy(trade[key]) for key in (
                      "pair", "liquidation_model", "liquidation_tier",
                      "tier_snapshot_hash", "account_scope", "tier_evidence_sha256")
                   if key in trade}
                  for trade in trades if trade.get("liquidation_model") == "binance_tiered"
              ],
              "funding": "unknown", "slippage": "unknown",
              "intrabar_peer_timing": "unknown_conservative_adverse_extreme" if phase == "intrabar" else None})

    forced_closed = set()

    def force_pair(phase: str) -> None:
        nonlocal forced_closed
        if not state["positions"] or any(pair not in candles for pair in state["positions"]):
            return
        triggered = set()
        for pair, position in state["positions"].items():
            field = ("open" if phase == "open" else
                     "low" if position["direction"] == 1 else "high")
            price = candles[pair][field]
            if (price - position["liquidation_price"]) * position["direction"] <= 0:
                triggered.add(pair)
        if not triggered:
            return
        prices, orders = {}, []
        for pair, position in state["positions"].items():
            price = (position["liquidation_price"] if pair in triggered else
                     candles[pair]["open"] if phase == "open" else
                     candles[pair]["low" if position["direction"] == 1 else "high"])
            prices[pair] = price
            order_id = _hash([strategy_id, timestamp, pair, "whole_pair_liquidation", position["trade_id"]])
            fill_model = ("open_bankruptcy_price" if pair in triggered and phase == "open" else
                          "intrabar_liquidation_price" if pair in triggered else
                          "synchronized_peer_open_after_leg_liquidation" if phase == "open" else
                          "conservative_peer_bar_extreme_after_leg_liquidation")
            orders.append({"order_id": order_id, "paper_order_id": "pair-liq-" + order_id,
                           "pair": pair, "kind": "exit", "status": "forced",
                           "group_id": position["group_id"], "atomic": True,
                           "reason": "liquidation" if pair in triggered else "paired_peer_liquidation",
                           "fill_model": fill_model})
        forced_closed.update(state["positions"])
        close_pair(orders, prices, triggered=triggered, phase=phase)

    force_pair("open")
    opens = {pair: candle["open"] for pair, candle in candles.items()}
    _mark(state, opens)
    pending, state["pending_orders"] = state["pending_orders"], []
    grouped = {}
    for order in pending:
        grouped.setdefault(order.get("group_id") or order["order_id"], []).append(order)
    fresh = observed_at_ms - (timestamp + bar_ms) <= model["max_decision_lag_ms"]
    eligible = []
    for orders in grouped.values():
        reason = None
        if any(order["pair"] in forced_closed and order["kind"] == "exit" for order in orders):
            reason = "superseded_by_whole_pair_open_liquidation"
        elif any(order["signal_candle_ms"] < session_boundary_ms for order in orders):
            reason = "restart_cancel"
        elif previous is None or timestamp != previous + bar_ms:
            reason = "gap_cancel"
        elif any(order["expected_fill_candle_ms"] != timestamp for order in orders):
            reason = "missed_fill_bar"
        elif any(order["pair"] not in candles for order in orders):
            reason = "atomic_leg_missing"
        elif not fresh:
            reason = "stale_closed_bar"
        elif any(len([item for item in orders if item["kind"] == kind]) not in (0, 2)
                 for kind in ("entry", "exit")):
            reason = "atomic_order_group_incomplete"
        if reason:
            for order in orders:
                cancel(order, reason)
        else:
            eligible.append(orders)
    for orders in eligible:
        exits = [order for order in orders if order["kind"] == "exit"]
        if exits:
            if set(order["pair"] for order in exits) != set(state["positions"]):
                for order in exits:
                    cancel(order, "atomic_exit_position_mismatch")
                continue
            close_pair(exits, {order["pair"]: opens[order["pair"]] for order in exits})
    for orders in eligible:
        entries = [order for order in orders if order["kind"] == "entry"]
        if not entries:
            continue
        plan = _pair_entry_plan(entries, opens, model)
        valuation = _mark(state, opens)
        remaining = model["target_exposure"] * valuation["equity"] - valuation["margin_used"]
        reason = ("execution_disabled" if model.get("execution_enabled") is False else
                  "entry_pair_atr_unavailable_or_invalid" if plan is None else
                  "pair_account_already_occupied" if state["positions"] else
                  "account_budget_exhausted" if remaining <= 0 or state["cash"] <= 0 else None)
        if reason:
            for order in entries:
                event("order_rejected", dict(order, status="rejected", reason=reason))
            continue
        weight = min(order.get("size_multiplier", 1) for order in entries)
        leg_leverages = [_matrix_leverage(model, order["pair"]) for order in entries]
        if matrix_mode:
            inverse_margin = sum(1.0 / item for item in leg_leverages)
            notional = min(
                remaining / inverse_margin,
                plan["risk_cap_notional_per_leg"],
                state["cash"] / (inverse_margin + 2 * fee_rate),
            ) * weight
            leg_margins = [notional / item for item in leg_leverages]
        else:
            margin = min(remaining / (2 * (1 + model["target_exposure"] * leverage * fee_rate)),
                         plan["risk_cap_notional_per_leg"] / leverage,
                         state["cash"] / (2 * (1 + leverage * fee_rate))) * weight
            notional = margin * leverage
            leg_margins = [margin, margin]
        if notional <= 0:
            for order in entries:
                event("order_rejected", dict(order, status="rejected", reason="zero_sizing"))
            continue
        frozen = dict(plan, actual_notional_per_leg=notional,
                      planned_loss_usdt=notional * (plan["stop_distance_pct"] + plan["round_trip_fee"]),
                      portfolio_margin=sum(leg_margins), portfolio_gross_notional=2 * notional)
        tiered_entries = {}
        if liquidation_model == "binance_tiered":
            provider_required = bool(
                model.get("leverage_by_symbol") or model.get("tier_snapshot_hash")
            )
            provider_issue = (_tier_provider_issue(
                tier_provider, model, tuple(order["pair"] for order in entries))
                              if provider_required else None)
            if provider_issue is not None:
                for order in entries:
                    event("order_rejected", dict(order, status="rejected",
                          reason="tier_snapshot_unavailable",
                          group_rejection_reason=provider_issue,
                          liquidation_model=liquidation_model,
                          tier_snapshot_hash=model.get("tier_snapshot_hash"),
                          tier_snapshot_issue=provider_issue))
                continue
            for order, entry_leverage in zip(entries, leg_leverages, strict=True):
                pair, direction, price = order["pair"], order["direction"], opens[order["pair"]]
                if tier_provider is None:
                    liquidation_price, liquidation_evidence = _tiered_liquidation_price(
                        pair, price, direction, entry_leverage, notional)
                else:
                    liquidation_price, liquidation_evidence = _tiered_liquidation_price(
                        pair, price, direction, entry_leverage, notional, tier_provider)
                tiered_entries[order["order_id"]] = {
                    "liquidation_price": liquidation_price,
                    "liquidation_evidence": liquidation_evidence,
                }
            tier_rejections = [
                entry for entry in tiered_entries.values()
                if entry["liquidation_evidence"].get("tier_rejection_reason")
            ]
            if tier_rejections:
                group_reason = next(
                    entry["liquidation_evidence"]["tier_rejection_reason"]
                    for entry in tiered_entries.values()
                    if entry["liquidation_evidence"].get("tier_rejection_reason")
                )
                for order in entries:
                    audit = tiered_entries[order["order_id"]]
                    event("order_rejected", dict(
                        order, status="rejected", reason=group_reason,
                        group_rejection_reason=group_reason,
                        liquidation_model=liquidation_model,
                        liquidation_tier=audit["liquidation_evidence"],
                        **_tier_event_fields(audit["liquidation_evidence"]),
                    ))
                continue
        for index, order in enumerate(entries):
            pair, direction, price = order["pair"], order["direction"], opens[order["pair"]]
            leverage = leg_leverages[index]
            margin = leg_margins[index]
            fee, quantity = notional * fee_rate, notional / price
            state["cash"] -= margin + fee
            state["fees_paid"] += fee
            pair_liquidation_price = price * (1 - direction / leverage)
            liquidation_evidence = None
            if liquidation_model == "binance_tiered":
                # 配对账户同样按档位取强平价；两条腿名义相同，但档位可能不同
                tiered = tiered_entries[order["order_id"]]
                pair_liquidation_price = tiered["liquidation_price"]
                liquidation_evidence = tiered["liquidation_evidence"]
            position = {"strategy_id": strategy_id, "pair": pair, "direction": direction,
                        "side": "long" if direction == 1 else "short", "quantity": quantity,
                        "leverage": leverage, "notional": notional, "entry_price": price,
                        "entry_notional": notional,
                        "mark_price": price, "margin": margin, "entry_fee": fee,
                        "liquidation_price": pair_liquidation_price,
                        "liquidation_model": liquidation_model,
                        "liquidation_tier": copy.deepcopy(liquidation_evidence),
                        "opened_candle_ms": timestamp, "entry_evidence": copy.deepcopy(order["evidence"]),
                        "group_id": order["group_id"], "paper_order_id": order["paper_order_id"],
                        "exchange_order_id": None, "trade_id": "trade-" + order["order_id"],
                        "unrealized_pnl": 0.0, "risk_sizing": copy.deepcopy(frozen),
                        **{key: copy.deepcopy(plan[key]) for key in
                           ("pair_group", "pair_legs", "pair_sides", "pair_entry_prices",
                            "entry_pair_atr_return", "pair_entry_reference_prices",
                            "entry_pair_coefficients", "pair_entry_rho", "risk_stop_atr_mult")}}
            state["positions"][pair] = position
            event("order_filled", dict(order, status="filled", fill_price=price,
                  quantity=quantity, margin=margin, leverage=leverage, notional=notional,
                  liquidation_price=position["liquidation_price"], fee=fee,
                  fill_candle_ms=timestamp, observed_at_ms=observed_at_ms,
                  liquidation_model=liquidation_model,
                  liquidation_tier=liquidation_evidence,
                  **_tier_event_fields(liquidation_evidence),
                  fill_model=EXECUTION_MODEL["fill_model"], simulation_fill_model=True,
                  risk_sizing=frozen, pair_group=plan["pair_group"]))
            event("position_opened", position)
    force_pair("intrabar")
    closes = {pair: candle["close"] for pair, candle in candles.items()}
    valuation = _mark(state, closes)
    state["warmup"] = _warmup(signal, state["warmup"], allowed_pairs)
    state["status"] = ("execution_blocked" if model.get("execution_enabled") is False else
                       "running" if signal.get("ready") else "warming_up")
    targets = signal.get("signals") or {}
    group = copy.deepcopy(signal.get("group") or {})
    active = next(iter(state["positions"].values()), None)
    if active and all(pair in closes for pair in active["pair_legs"]):
        pair_return = sum(side * (closes[pair] / active["pair_entry_prices"][pair] - 1)
                          for pair, side in zip(active["pair_legs"], active["pair_sides"], strict=True))
        if pair_return <= -active["risk_stop_atr_mult"] * active["entry_pair_atr_return"]:
            targets = copy.deepcopy(targets)
            group = {"atomic": True, "legs": active["pair_legs"], "pair_group": active["pair_group"]}
            for pair in active["pair_legs"]:
                targets[pair] = {"target_side": 0, "candle_utc": timestamp,
                                 "reason": "pair_stop_loss_close_confirmed", "size_multiplier": 1,
                                 "evidence": {"pair_return": pair_return,
                                              "entry_pair_atr_return": active["entry_pair_atr_return"],
                                              "pair_group": active["pair_group"]}}
    legs = group.get("legs", active["pair_legs"] if active else [])
    decisions = []
    for pair in legs:
        info = targets.get(pair)
        if info is None or pair not in allowed_pairs:
            continue
        target = info.get("target_side")
        if target is not None and (isinstance(target, bool) or target not in (-1, 0, 1)):
            raise ValueError("target_side must be -1/0/1/null")
        if info.get("candle_utc") is not None and _ms(info["candle_utc"]) != timestamp:
            raise ValueError("selected pair signal timestamp does not match closed bar")
        multiplier = _number(info.get("size_multiplier", 1), "size_multiplier")
        if not 0 <= multiplier <= 1:
            raise ValueError("size_multiplier must be in [0,1]")
        decisions.append({"pair": pair, "target_side": target, "reason": info.get("reason", "signal"),
                          "evidence": _audit_atr_evidence(info.get("evidence", {})),
                          "size_multiplier": multiplier})
    sides = [decision["target_side"] for decision in decisions]
    valid = (not decisions or bool(group.get("atomic")) and len(legs) == 2
             and len(set(legs)) == 2 and len(decisions) == 2
             and sides in ([None, None], [0, 0], [1, -1], [-1, 1]))
    event("decision", {"ready": bool(signal.get("ready")), "warmup": state["warmup"],
                       "signals": decisions, "group": group or None,
                       "signal_fingerprint": _hash(_audit_atr_evidence(signal))})
    if not valid:
        event("entry_denied", {"reason": "atomic_signal_group_incomplete_or_invalid", "group": group})
        decisions = []
    if active and decisions and set(legs) != set(state["positions"]):
        event("entry_denied", {"reason": "pair_account_already_occupied", "group": group})
        decisions = []
    entry_requested = bool(decisions and sides in ([1, -1], [-1, 1]))
    same_directions = bool(active and decisions and all(
        state["positions"][decision["pair"]]["direction"] == decision["target_side"] for decision in decisions))
    new_group_id = _hash([strategy_id, timestamp, "atomic_pair", legs])
    entry_denied = None
    if entry_requested and not same_directions:
        proposed = [dict(decision, direction=decision["target_side"], signal_candle_ms=timestamp)
                    for decision in decisions]
        entry_denied = ("execution_disabled" if model.get("execution_enabled") is False else
                        "warmup_or_stale_or_missing_data" if not signal.get("ready") or not fresh
                            or any(pair not in candles for pair in legs) else
                        "entry_pair_atr_unavailable_or_invalid" if _pair_entry_plan(proposed, closes, model) is None
                        else None)
        if entry_denied:
            for decision in decisions:
                event("entry_denied", dict(decision, reason=entry_denied))
    for decision in decisions:
        pair, target = decision["pair"], decision["target_side"]
        if target is None or same_directions:
            continue
        existing = state["positions"].get(pair)
        intents = []
        if existing:
            intents.append(("exit", existing["direction"], existing["group_id"]))
        if target and entry_denied is None:
            intents.append(("entry", target, new_group_id))
        for kind, direction, group_id in intents:
            order_id = _hash([strategy_id, timestamp, pair, kind, direction, group_id])
            order = dict(decision, order_id=order_id, paper_order_id="pair-order-" + order_id,
                         exchange_order_id=None, direction=direction, kind=kind, status="pending",
                         signal_candle_ms=timestamp, expected_fill_candle_ms=timestamp + bar_ms,
                         observed_at_ms=observed_at_ms, signal_observed_at_ms=observed_at_ms,
                         group_id=group_id, atomic=True, rule_hash=state["rule_hash"],
                         data_fingerprint=fingerprint, fill_model=EXECUTION_MODEL["fill_model"],
                         side="long" if direction == 1 else "short",
                         buy_sell="buy" if (kind == "entry") == (direction == 1) else "sell")
            state["pending_orders"].append(order)
            event("order_submitted", order)
    valuation = _mark(state)
    state["peak_equity"] = max(state["peak_equity"], valuation["equity"])
    state["max_drawdown_ratio"] = max(state["max_drawdown_ratio"], 1 - valuation["equity"] / state["peak_equity"])
    state["last_candle_ms"], state["last_candle_fingerprint"] = timestamp, fingerprint
    state["last_observed_at_ms"] = observed_at_ms
    event("equity_snapshot", dict(valuation, timestamp=timestamp, observed_at_ms=observed_at_ms,
          cash=state["cash"], realized_pnl=state["realized_pnl"], fees_paid=state["fees_paid"],
          open_position_count=len(state["positions"])))
    expected = model["initial_capital"] + state["realized_pnl"] + valuation["unrealized_pnl"] - valuation["open_entry_fees"]
    if (not math.isfinite(valuation["equity"]) or not math.isfinite(state["cash"])
            or state["cash"] < -1e-7 or abs(expected - valuation["equity"]) > 1e-6):
        raise ValueError("invalid pair account capital; refusing to commit simulation batch")
    return state, events


class StrategySimulation:
    """Storage adapter: one row lock and transaction per independent account."""

    def __init__(self, store, clock_ms=None):
        self.store = store
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._preview_states = {}

    def ensure_accounts(self, specs: list[dict], observed_boundary_ms: int) -> list[str]:
        requested = [str(item["strategy_id"]) for item in specs]
        if any(not item for item in requested) or len(requested) != len(set(requested)):
            raise ValueError("strategy IDs must be nonempty and unique")
        ids = []
        for spec in specs:
            strategy_id = str(spec["strategy_id"])
            if not strategy_id or strategy_id in ids:
                raise ValueError("strategy IDs must be nonempty and unique")
            identity = execution_identity(spec)
            state = initial_state(spec, observed_boundary_ms)
            with self.store._connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("strategy-sim:" + strategy_id,))
                existing = conn.execute("SELECT * FROM strategy_sim_accounts WHERE strategy_id=%s FOR UPDATE",
                                        (strategy_id,)).fetchone()
                if existing:
                    if existing["rule_hash"] != identity["rule_hash"] or existing["execution_hash"] != identity["execution_hash"]:
                        raise ValueError("rule/execution change requires a new strategy identity")
                else:
                    conn.execute("""INSERT INTO strategy_sim_accounts
                        (strategy_id,rule_hash,execution_hash,definition,execution,initial_capital,state)
                        VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (strategy_id, identity["rule_hash"], identity["execution_hash"], self.store._json(spec),
                         self.store._json(identity["execution"]), identity["execution"]["initial_capital"],
                         self.store._json(state)))
                    payload = {"strategy_id": strategy_id, "initial_capital": state["cash"],
                               "observed_boundary_ms": _ms(observed_boundary_ms),
                               "rule_hash": identity["rule_hash"], "execution_hash": identity["execution_hash"]}
                    self._append(conn, [{"event_id": _hash([strategy_id, "account_created"]),
                        "strategy_id": strategy_id, "event_type": "account_created",
                        "candle_ms": None, "observed_at_ms": self.clock_ms(), "rule_hash": identity["rule_hash"],
                        "data_fingerprint": _hash(payload), "payload": payload}])
            ids.append(strategy_id)
        return ids

    def _append(self, conn, events: list[dict]) -> None:
        for item in events:
            conn.execute("""INSERT INTO strategy_sim_events
                (event_id,strategy_id,event_type,candle_ms,observed_at_ms,rule_hash,data_fingerprint,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (item["event_id"], item["strategy_id"], item["event_type"], item["candle_ms"],
                 item["observed_at_ms"], item["rule_hash"], item["data_fingerprint"], self.store._json(item["payload"])))

    def update_warmup(self, signals_by_strategy: dict, observed_at_ms: int | None = None,
                      *, diagnostic_only: bool = False) -> None:
        """Refresh indicator readiness without entering the execution path.

        Periodic diagnostics preserve execution status and skip unchanged
        values. Startup callers retain the original status transition.
        """
        observed_at_ms = _ms(observed_at_ms if observed_at_ms is not None else self.clock_ms())
        for strategy_id, signal in signals_by_strategy.items():
            with self.store._connection() as conn:
                row = conn.execute("SELECT * FROM strategy_sim_accounts WHERE strategy_id=%s FOR UPDATE",
                                   (strategy_id,)).fetchone()
                if row is None or signal.get("rule_hash") != row["rule_hash"]:
                    raise ValueError("warmup rule/strategy does not match existing account")
                state = row["state"]
                execution = row.get("execution") or {}
                required_pairs = tuple(execution.get("execution_universe", PAIRS))
                warmup = _warmup(signal, {"ready": bool(signal.get("ready"))},
                                 required_pairs)
                if diagnostic_only and state.get("warmup") == warmup:
                    continue
                state["warmup"] = warmup
                if not diagnostic_only:
                    state["status"] = "awaiting_new_closed_bar" if signal.get("ready") else "warming_up"
                state["warmup_observed_at_ms"] = observed_at_ms
                conn.execute("UPDATE strategy_sim_accounts SET state=%s,updated_at=CURRENT_TIMESTAMP WHERE strategy_id=%s",
                             (self.store._json(state), strategy_id))

    def process_batch(self, candles_by_pair: dict, signals_by_strategy: dict,
                      observed_at_ms: int | None = None, session_boundary_ms: int = 0,
                      *, timeframe: str | None = None) -> dict:
        observed_at_ms = _ms(observed_at_ms if observed_at_ms is not None else self.clock_ms())
        if timeframe is not None:
            timeframe = str(timeframe)
            if timeframe not in TIMEFRAME_MS:
                raise ValueError(f"unsupported execution timeframe: {timeframe}")
        processed = {}
        for strategy_id, signal in signals_by_strategy.items():
            with self.store._connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("strategy-sim:" + strategy_id,))
                row = conn.execute("SELECT * FROM strategy_sim_accounts WHERE strategy_id=%s FOR UPDATE",
                                   (strategy_id,)).fetchone()
                if row is None:
                    raise ValueError("simulation account must be explicitly initialized")
                if timeframe is not None:
                    account_timeframe = str((row.get("execution") or {}).get("timeframe", "5m"))
                    if account_timeframe != timeframe:
                        raise ValueError("process batch timeframe does not match strategy account")
                # The account may have been disabled after the service built
                # its signal batch (for example, by the retirement SQL). Keep
                # the append-only row queryable, but fail closed before any
                # state transition or event append. Existing positions are
                # deliberately left untouched for an explicit close policy.
                if not _is_active_execution_account(row):
                    self._preview_states.pop(strategy_id, None)
                    processed[strategy_id] = {
                        "events": 0,
                        "last_candle_ms": row["state"].get("last_candle_ms"),
                        "open_position_count": len(row["state"].get("positions", {})),
                        "execution_skipped": True,
                    }
                    continue
                preview = self._preview_states.get(strategy_id)
                if preview is not None:
                    preview_identity = execution_identity(row["definition"])
                    preview_candles, _ = _validate_candles(
                        candles_by_pair, observed_at_ms,
                        bar_ms=preview_identity["execution"]["bar_ms"],
                        allowed_pairs=tuple(preview_identity["execution"].get("execution_universe", PAIRS)))
                    actual = {"state_hash": _hash(row["state"]), "candle_hash": _hash(preview_candles),
                              "observed_at_ms": observed_at_ms, "session_boundary_ms": session_boundary_ms}
                    if preview != actual:
                        raise ValueError("inputs/account changed after fill preview; reevaluate signals before committing")
                state, events = apply_closed_batch(row["state"], row["definition"], candles_by_pair,
                                                  signal, observed_at_ms, session_boundary_ms)
                self._append(conn, events)
                conn.execute("UPDATE strategy_sim_accounts SET state=%s,updated_at=CURRENT_TIMESTAMP WHERE strategy_id=%s",
                             (self.store._json(state), strategy_id))
                processed[strategy_id] = {"events": len(events), "last_candle_ms": state["last_candle_ms"],
                                           "open_position_count": len(state["positions"])}
            self._preview_states.pop(strategy_id, None)
        return {"accounts": processed, "observed_at_ms": observed_at_ms}

    def preview_positions(self, candles_by_pair: dict, observed_at_ms: int,
                          session_boundary_ms: int, *, timeframe: str = "5m",
                          strategy_ids: list[str] | tuple[str, ...] | None = None) -> dict:
        """Read-only projection of next-open fills before evaluating close exits.

        Preview and commit share apply_closed_batch, so prices, fees, sizing and
        cancellations cannot diverge. Commit also checks the state has not changed.

        ``timeframe`` selects the execution arm whose candles are supplied.  The
        default remains 5m for callers that predate native multi-timeframe arms;
        callers processing 15m/1h/1d must select that timeframe explicitly so a
        candle batch cannot accidentally be applied to another arm.

        Explicit ``strategy_ids`` restricts the projection to service-selected
        accounts and selects each account's trade legs from a shared candle
        batch. Omitted IDs preserve the earlier whole-arm preview contract.
        """
        timeframe = str(timeframe)
        if timeframe not in TIMEFRAME_MS:
            raise ValueError(f"unsupported execution timeframe: {timeframe}")
        with self.store._connection() as conn:
            # Archived accounts remain queryable for audit, but the active
            # projection also includes explicitly enabled 2x2 arms.  Filter
            # in Python so the variant marker is handled consistently across
            # PostgreSQL JSON implementations and test doubles.
            rows = conn.execute("""SELECT * FROM strategy_sim_accounts
                WHERE COALESCE(execution->>'timeframe', '5m')=%s
                ORDER BY strategy_id""",
                                (timeframe,)).fetchall()
        rows = [row for row in rows if _is_active_execution_account(row)]
        if strategy_ids is not None:
            selected = set(strategy_ids)
            rows = [row for row in rows if row["strategy_id"] in selected]
        result = {}
        for row in rows:
            strategy_id = row["strategy_id"]
            preview_identity = execution_identity(row["definition"])
            allowed_pairs = tuple(preview_identity["execution"].get("execution_universe", PAIRS))
            account_candles = candles_by_pair
            if strategy_ids is not None:
                account_candles = {pair: candles_by_pair[pair] for pair in allowed_pairs
                                   if pair in candles_by_pair}
            neutral = {"strategy_id": strategy_id, "rule_hash": row["rule_hash"],
                       "ready": True, "warmup": row["state"]["warmup"], "signals": {}}
            state, _ = apply_closed_batch(row["state"], row["definition"], account_candles,
                                          neutral, observed_at_ms, session_boundary_ms)
            normalized_candles, _ = _validate_candles(
                account_candles, observed_at_ms,
                bar_ms=preview_identity["execution"]["bar_ms"],
                allowed_pairs=allowed_pairs)
            self._preview_states[strategy_id] = {"state_hash": _hash(row["state"]),
                "candle_hash": _hash(normalized_candles), "observed_at_ms": observed_at_ms,
                "session_boundary_ms": session_boundary_ms}
            result[strategy_id] = self._signal_positions(state)
        return result

    @staticmethod
    def _signal_positions(state: dict) -> dict:
        return {pair: dict(position, side=position["direction"])
                for pair, position in state["positions"].items()}

    def positions_by_strategy(self, *, timeframe: str = "5m") -> dict:
        timeframe = str(timeframe)
        if timeframe not in TIMEFRAME_MS:
            raise ValueError(f"unsupported execution timeframe: {timeframe}")
        with self.store._connection() as conn:
            rows = conn.execute("""SELECT strategy_id,state,execution FROM strategy_sim_accounts
                WHERE COALESCE(execution->>'timeframe', '5m')=%s
                ORDER BY strategy_id""",
                                (timeframe,)).fetchall()
        rows = [row for row in rows if _is_active_execution_account(row)]
        return {row["strategy_id"]: self._signal_positions(row["state"]) for row in rows}

    @staticmethod
    def _account(row: dict) -> dict:
        state = copy.deepcopy(row["state"])
        valuation = _mark(state)
        spec, capital = row["definition"], float(row["initial_capital"])
        execution = row["execution"]
        active = _is_active_execution_account(row)
        count = state["closed_trade_count"]
        positions = list(state["positions"].values())
        return {"strategy_id": row["strategy_id"], "label": spec.get("label", spec.get("name", row["strategy_id"])),
                # Project immutable experiment metadata at the account root so
                # the API/UI can explain arm isolation and blocked data without
                # requiring callers to unpack the full frozen definition.
                "arm_id": spec.get("arm_id"), "variant_of": spec.get("variant_of"),
                "variant_label": spec.get("variant_label"),
                "data_status": spec.get("data_status"),
                "sample_population": spec.get("sample_population", "legacy_frozen_control"),
                "sample_quality_policy": {"cutoff_ms": SAMPLE_QUALITY_CUTOFF_MS,
                                          "timezone": "Asia/Shanghai",
                                          "pre_cutoff": "stop_definition_defect_period",
                                          "pre_cutoff_eligible": False},
                "initial_capital": capital, "currency": "USDT", "cash": state["cash"],
                **valuation, "realized_pnl": state["realized_pnl"], "fees_paid": state["fees_paid"],
                "total_return_ratio": valuation["equity"] / capital - 1,
                "max_drawdown_ratio": state["max_drawdown_ratio"],
                "open_positions": positions, "open_position_count": len(positions),
                "pending_order_count": len(state["pending_orders"]), "closed_trade_count": count,
                "win_rate": state["winning_trade_count"] / count if count else None,
                "rule_hash": row["rule_hash"], "execution_hash": row["execution_hash"],
                "definition": spec, "execution": execution, "warmup": state["warmup"],
                "status": state["status"] if active else "archived",
                "lifecycle": "active" if active else "archived",
                "last_candle_ms": state["last_candle_ms"],
                "last_observed_at_ms": state["last_observed_at_ms"],
                "observed_boundary_ms": state["observed_boundary_ms"],
                "performance_scope": "modeled_fees_only", "funding": "unknown", "slippage": "unknown"}

    def overview(self) -> dict:
        with self.store._connection() as conn:
            rows = conn.execute("SELECT * FROM strategy_sim_accounts ORDER BY strategy_id").fetchall()
        # Keep superseded accounts in the append-only database for audit, while
        # the active lab view also exposes explicitly enabled 2x2 arms.
        rows = [row for row in rows if _is_active_execution_account(row)]
        return {"accounts": [self._account(row) for row in rows], "execution": dict(EXECUTION_MODEL),
                "execution_model": dict(EXECUTION_MODEL),
                "scope": "forward_research", "limitations": list(LIMITATIONS)}

    def account_detail(self, strategy_id: str, limit: int = 100) -> dict | None:
        limit = max(1, min(1000, int(limit)))
        with self.store._connection() as conn:
            row = conn.execute("SELECT * FROM strategy_sim_accounts WHERE strategy_id=%s", (strategy_id,)).fetchone()
            if row is None:
                return None
            events = conn.execute("""SELECT event_id,event_type,candle_ms,observed_at_ms,rule_hash,
                data_fingerprint,payload FROM strategy_sim_events WHERE strategy_id=%s
                ORDER BY sequence_id DESC LIMIT %s""", (strategy_id, limit)).fetchall()
            if (row.get("execution") or {}).get("risk_sizing_mode") == "entry_pair_atr":
                trade_rows = conn.execute("""SELECT payload FROM strategy_sim_events
                    WHERE strategy_id=%s AND event_type='pair_trade_closed' ORDER BY sequence_id DESC LIMIT %s""",
                    (strategy_id, limit)).fetchall()
            else:
                trade_rows = conn.execute("""SELECT payload FROM strategy_sim_events
                    WHERE strategy_id=%s AND event_type='trade_closed' ORDER BY sequence_id DESC LIMIT %s""",
                    (strategy_id, limit)).fetchall()
            equity_rows = conn.execute("""SELECT payload FROM strategy_sim_events
                WHERE strategy_id=%s AND event_type='equity_snapshot' ORDER BY sequence_id DESC LIMIT %s""",
                (strategy_id, limit)).fetchall()
            # Latest state per order; a fill/cancel never overwrites its audit row.
            orders = conn.execute("""SELECT DISTINCT ON (payload->>'order_id') payload,sequence_id
                FROM strategy_sim_events WHERE strategy_id=%s
                AND event_type IN ('order_submitted','order_filled','order_cancelled','order_rejected')
                ORDER BY payload->>'order_id',sequence_id DESC""", (strategy_id,)).fetchall()
        orders.sort(key=lambda item: item["sequence_id"], reverse=True)
        return {"account": self._account(row), "orders": [item["payload"] for item in orders[:limit]],
                "trades": [dict(item["payload"], **sample_annotation(row["definition"], item["payload"]))
                           for item in trade_rows],
                "equity_curve": [item["payload"] for item in reversed(equity_rows)],
                "events": [dict(item, strategy_id=strategy_id,
                                **sample_annotation(row["definition"], item)) for item in events],
                "limitations": list(LIMITATIONS)}
