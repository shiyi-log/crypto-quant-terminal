"""One frozen paper identity mirrored into Binance Demo, never a live endpoint.

The paper ledger remains read-only.  Its forward order intents are the common
signal; an exchange fill is never replaced by a paper next-open assumption.
Credentials belong to the caller, which injects a guarded Demo-only adapter.
"""
from __future__ import annotations

import argparse
import copy
from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import threading
import time

from core.demo.storage.demo_store import ABSENT_LOOKUP_TERMINAL_STATUS
from core.demo.policy.demo_risk import DemoRiskPolicy
from core.runtime.gate_registry import GateRegistry

DEMO_POLICY_VERSION = "binance-demo-single-paper-v1"
HOST = "demo-fapi.binance.com"
LOGGER = logging.getLogger("__main__" if __name__ == "__main__" else "demo_execution_service")
TERMINAL = {"filled", "canceled", "cancelled", "rejected", "expired",
            ABSENT_LOOKUP_TERMINAL_STATUS}
ACTUAL_STOP_EXECUTION_MODE = "close_confirmed_closed_candle_poll_reduce_only_market"
BURST_SIGNAL_SOURCE = "database_live_closed_candle_forward_burst"


def _status(value):
    status = str(value).lower()
    return {"new": "open", "partiallyfilled": "partially_filled"}.get(status, status)


def derive_round_trips(fills, orders=None):
    """Actual chronological fill accounting; unknown costs never become zero."""
    active, completed = {}, []
    def order_key(item):
        trade_id = str(item["exchange_trade_id"])
        return (int(item["timestamp_ms"]), 0, int(trade_id)) if trade_id.isdigit() else (int(item["timestamp_ms"]), 1, trade_id)
    for fill in sorted(fills, key=order_key):
        pair = fill["pair"]
        quantity = _decimal(fill["quantity"], positive=True)
        signed = quantity if fill["side"] == "buy" else -quantity
        group = active.setdefault(pair, {"pair": pair, "opened_ms": int(fill["timestamp_ms"]),
            "signed_quantity": Decimal(0), "gross": Decimal(0), "gross_known": True,
            "commission": {}, "fee_known": True, "maker_fills": 0, "taker_fills": 0,
            "unknown_liquidity_fills": 0, "fills": [], "clients": set()})
        if group["signed_quantity"] and group["signed_quantity"] * signed < 0 and abs(signed) > abs(group["signed_quantity"]):
            raise ValueError("fill sequence crosses a net position; cannot attribute round trip")
        group["signed_quantity"] += signed
        group["fills"].append(fill["exchange_trade_id"])
        if fill.get("client_id"):
            group["clients"].add(fill["client_id"])
        pnl = fill.get("realized_pnl")
        if pnl is None:
            group["gross_known"] = False
        else:
            group["gross"] += _decimal(pnl)
        fee, asset = fill.get("commission"), fill.get("commission_asset")
        if fee is None or asset is None or fill.get("commission_conflict"):
            group["fee_known"] = False
        else:
            group["commission"][asset] = group["commission"].get(asset, Decimal(0)) + _decimal(fee)
        maker = fill.get("is_maker")
        group["maker_fills" if maker is True else "taker_fills" if maker is False else "unknown_liquidity_fills"] += 1
        if group["signed_quantity"] == 0:
            fee_usdt_known = group["fee_known"] and set(group["commission"]) <= {"USDT"}
            net = group["gross"] - group["commission"].get("USDT", Decimal(0)) if fee_usdt_known and group["gross_known"] else None
            completed.append({"pair": pair, "opened_ms": group["opened_ms"],
                "closed_ms": int(fill["timestamp_ms"]),
                "hold_seconds": str(Decimal(int(fill["timestamp_ms"]) - group["opened_ms"]) / 1000),
                "actual_realized_pnl_usdt": str(group["gross"]) if group["gross_known"] else None,
                "actual_commission_by_asset": {asset: str(fee) for asset, fee in group["commission"].items()},
                "actual_net_trading_pnl_usdt": str(net) if net is not None else None,
                "fee_complete": group["fee_known"], "usdt_conversion_known": fee_usdt_known,
                "maker_fills": group["maker_fills"], "taker_fills": group["taker_fills"],
                "unknown_liquidity_fills": group["unknown_liquidity_fills"],
                "exchange_trade_ids": group["fills"], "trading_pnl_excludes_funding": True,
                "client_ids": sorted(group["clients"]),
                "environment": "binance_demo", "live_profitability_verified": False})
            del active[pair]
    if orders is not None:
        totals = {}
        for fill in fills:
            client_id = fill["client_id"]
            totals[client_id] = totals.get(client_id, Decimal(0)) + _decimal(fill["quantity"])
        incomplete = {row["client_id"] for row in orders
                      if _decimal(row["filled_quantity"]) != totals.get(row["client_id"], Decimal(0))}
        for trade in completed:
            complete = not bool(set(trade["client_ids"]) & incomplete)
            trade["fill_reconciliation_complete"] = complete
            if not complete:
                trade["actual_realized_pnl_usdt"] = None
                trade["actual_net_trading_pnl_usdt"] = None
                trade["fee_complete"] = False
    return completed


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _decimal(value, *, positive=False):
    if isinstance(value, bool):
        raise ValueError("invalid decimal")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("invalid decimal") from exc
    if not number.is_finite() or (positive and number <= 0):
        raise ValueError("invalid decimal")
    return number


def _stamp(value):
    if isinstance(value, bool) or int(value) != value or value < 0:
        raise ValueError("invalid millisecond timestamp")
    return int(value)


def signal_reference_evidence(candle, timeframe):
    """Freeze a live-paper candle close separately from the Demo order price."""
    evidence = {"signal_reference_price": None, "reference_source": None,
                "reference_timestamp_ms": None,
                "reference_comparison_scope": "demo_vs_live_paper_includes_environment_and_latency",
                "live_executable_slippage_verified": False}
    if not isinstance(candle, dict) or candle.get("extras", {}).get("closed") is not True:
        return evidence
    try:
        from core.research.strategies.strategy_data import TIMEFRAME_MS
        price = str(_decimal(candle["close"], positive=True))
        closed_ms = _stamp(candle["timestamp"]) + TIMEFRAME_MS[timeframe]
    except (KeyError, TypeError, ValueError):
        return evidence
    return {**evidence, "signal_reference_price": price,
            "reference_source": "paper_closed_candle_from_live_market",
            "reference_timestamp_ms": closed_ms,
            "reference_candle_provenance": {
                "target_timeframe": timeframe,
                "source_timeframe": candle["extras"].get("source_timeframe", timeframe),
                "source_bars": candle["extras"].get("source_bars", 1),
                "source_input_fingerprint": candle["extras"].get("source_input_fingerprint"),
                "resampled": candle["extras"].get("resampled_for_demo_reference") is True}}


def attempted_entry_outcomes(orders, rejection_records=None):
    """Return visible entry-attempt metrics without claiming exchange acceptance.

    An attempt is durably claimed (or has an exchange order id), including
    unresolved rows.  The historical terminal/unfilled fields intentionally
    retain their old population and semantics for API compatibility. The
    rejection rate uses all attempts; non-fill rate uses exchange-accepted
    submissions because an unknown submission is not evidence of a zero fill.
    """
    attempted = [order for order in orders if not order.get("reduce_only")
                 and (order.get("submission_attempts") == 1
                      or order.get("exchange_order_id") is not None)]
    terminal = [order for order in attempted if order["status"] in {
        "filled", "canceled", "rejected", "expired", ABSENT_LOOKUP_TERMINAL_STATUS}]
    unfilled = sum(_decimal(order.get("filled_quantity", 0)) == 0 for order in terminal)
    rejected_kinds = {"OrderNotFillable", "OrderImmediatelyFillable"}
    rejection_rows = []
    seen_rejections = set()
    def add_rejection(observation, kind, order):
        key = (str(order.get("client_id")), kind)
        if key not in seen_rejections:
            seen_rejections.add(key)
            rejection_rows.append((observation, kind, order))
    order_by_client = {str(order.get("client_id")): order for order in attempted
                       if order.get("client_id") is not None}
    for order in attempted:
        for observation in order.get("audit_observations") or []:
            raw = observation.get("raw") or {}
            kind = (raw.get("exchange_error_kind") or raw.get("error_kind")
                    or observation.get("exchange_error_kind") or observation.get("error_kind"))
            if kind in rejected_kinds:
                add_rejection(observation, kind, order)
    # Exchange rejection subtypes are kept in comparison evidence rather than
    # exchange raw/audit payloads.  That keeps the raw-evidence redaction
    # contract while making R4's breakdown visible to the runner/API.
    records = rejection_records if isinstance(rejection_records, (list, tuple)) else ()
    for record in records:
        payload = record.get("payload", record) or {}
        kind = payload.get("exchange_error_kind")
        order = order_by_client.get(str(payload.get("client_id")))
        if kind in rejected_kinds and order is not None:
            add_rejection(record, kind, order)
    expired_non_fill = [order for order in terminal
                        if order["status"] in {"canceled", "expired"}
                        and _decimal(order.get("filled_quantity", 0)) == 0
                        and (order.get("exchange_order_id") is not None
                             or order.get("submission_attempts") == 1)]
    partial = [order for order in attempted
               if _decimal(order.get("filled_quantity", 0)) > 0
               and order.get("quantity") is not None
               and _decimal(order.get("filled_quantity", 0)) < _decimal(order["quantity"])]
    full = [order for order in attempted
            if _decimal(order.get("filled_quantity", 0)) > 0
            and (order.get("quantity") is None
                 or _decimal(order.get("filled_quantity", 0)) >= _decimal(order["quantity"]))]
    last_rejection = None
    if rejection_rows:
        def rejection_time(item):
            observation, _kind, order = item
            observed = observation.get("exchange_updated_ms")
            try:
                observed = int(observed) if observed is not None and int(observed) >= 0 else None
            except (TypeError, ValueError):
                observed = None
            observed = observed or observation.get("observed_ms") or order.get("created_ms", 0)
            return int(observed)
        last_rejection = max(rejection_rows, key=rejection_time)
    last_rejection_ms = (rejection_time(last_rejection)
                         if last_rejection is not None else None)
    rejection_count = len(rejection_rows)
    submitted_count = sum(order.get("exchange_order_id") is not None for order in attempted)
    attempt_count = len(attempted)
    non_fill_count = len(expired_non_fill)
    return {
        "entry_attempts": attempt_count,
        "entry_submitted": submitted_count,
        "entry_rejected_order_not_fillable": rejection_count,
        "entry_expired_non_fill": len(expired_non_fill),
        "entry_filled": len(full),
        "entry_partial": len(partial),
        "rejection_rate": rejection_count / attempt_count if attempt_count else None,
        # Non-fill is the B-class outcome after an exchange accepted the
        # order; deterministic post-only rejection has its own rate above.
        "non_fill_rate": non_fill_count / submitted_count if submitted_count else None,
        "total_entry_failure_rate": (rejection_count + non_fill_count) / attempt_count
        if attempt_count else None,
        "last_rejection_ms": last_rejection_ms,
        "last_rejection_kind": last_rejection[1] if last_rejection is not None else None,
        "terminal_entry_count": len(terminal),
        "unfilled_entry_count": unfilled,
        "unfilled_entry_ratio": unfilled / len(terminal) if terminal else None,
        "unfilled_entry_population": "terminal_attempted_entries_not_verified_accepted",
        "unfilled_entry_definition": "zero_reported_filled_quantity_in_terminal_attempted_entry",
    }


@dataclass(frozen=True)
class DemoRunnerConfig:
    strategy_id: str
    virtual_account_key: str = "demo_default"
    trading_enabled: bool = False
    max_notional_usdt: str = "1000"
    entry_order_ttl_ms: int = 30_000
    max_signal_lag_ms: int = 90_000
    poll_interval_ms: int = 5_000

    def __post_init__(self):
        if not self.strategy_id or not self.virtual_account_key:
            raise ValueError("one explicit paper identity and Demo account are required")
        if not isinstance(self.trading_enabled, bool):
            raise ValueError("trading_enabled must be boolean")
        _decimal(self.max_notional_usdt, positive=True)
        for value in (self.entry_order_ttl_ms, self.max_signal_lag_ms, self.poll_interval_ms):
            if isinstance(value, bool) or int(value) != value or not 100 <= value <= 300_000:
                raise ValueError("invalid Demo timing limit")

    def policy(self):
        return {"version": DEMO_POLICY_VERSION, "endpoint_host": HOST,
                "strategy_id": self.strategy_id, "virtual_account_key": self.virtual_account_key,
                "max_notional_usdt": str(_decimal(self.max_notional_usdt, positive=True)),
                "entry_order_ttl_ms": self.entry_order_ttl_ms,
                "max_signal_lag_ms": self.max_signal_lag_ms,
                "entry_type": "post_only_limit_at_signal_close",
                "protective_exit_type": "reduce_only_market",
                "sizing": "paper_atr_risk_proxy_capped_by_demo_notional",
                "risk_loss_bound": "not_guaranteed_gap_execution_fee_unknown",
                "comparison_scope": "same_signal_execution_only_not_full_portfolio_returns"}


class PaperEventSource:
    """Only reads existing paper identities and append-only execution events."""

    def __init__(self, data_store, *, clock_ms=None):
        self.store = data_store
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def account(self, strategy_id):
        with self.store._connection() as conn:
            row = conn.execute("SELECT * FROM strategy_sim_accounts WHERE strategy_id=%s",
                               (strategy_id,)).fetchone()
        if row is None:
            raise ValueError("paper account does not exist")
        # Validate the actual frozen definition, rather than a mutable proposal.
        from core.research.strategies.strategy_simulation import execution_identity
        identity = execution_identity(row["definition"])
        if (identity["rule_hash"] != row["rule_hash"]
                or identity["execution_hash"] != row["execution_hash"]):
            raise ValueError("frozen paper identity mismatch")
        return copy.deepcopy(row)

    def latest_sequence(self, strategy_id):
        with self.store._connection() as conn:
            row = conn.execute("SELECT COALESCE(MAX(sequence_id),0) AS sequence_id "
                               "FROM strategy_sim_events WHERE strategy_id=%s",
                               (strategy_id,)).fetchone()
        return int(row["sequence_id"])

    def events(self, strategy_id, after_sequence, limit=1000):
        with self.store._connection() as conn:
            rows = conn.execute("SELECT * FROM strategy_sim_events WHERE strategy_id=%s "
                                "AND sequence_id>%s ORDER BY sequence_id LIMIT %s",
                                (strategy_id, int(after_sequence), int(limit))).fetchall()
        return rows

    def closed_candle(self, pair, timeframe, candle_ms=None):
        from core.demo.runtime.demo_candle_source import closed_demo_candle
        return closed_demo_candle(self.store, pair, timeframe, now_ms=self.clock_ms(),
                                  candle_ms=candle_ms)


class DemoExecutionService:
    """Caller-owned lifecycle: pause still reconciles and protects owned exposure.

    ``start`` is the human Demo gate.  ``cycle`` is serialized and can be called
    by a controller thread.  Stopping entries never abandons an open position.
    A submission is claimed durably BEFORE the HTTP call and is attempted once.
    """

    def __init__(self, adapter, demo_store, paper_source, config, *, clock_ms=None,
                 gate_registry=None, risk_store=None, native_protection_required=False,
                 safety_runtime=None, safety_runtime_required=False, account_writer_lock=None):
        self.adapter, self.store, self.paper = adapter, demo_store, paper_source
        # 订单仍按策略账本隔离；风险按同一交易所账户共享，切换策略不得
        # 重置日锁、冷却或阶段回撤。控制器注入稳定账户范围的风险账本。
        self.risk_store = risk_store if risk_store is not None else demo_store
        self._shared_risk_store = risk_store is not None
        self.native_protection_required = bool(native_protection_required)
        self.safety_runtime = safety_runtime
        self.safety_runtime_required = bool(safety_runtime_required or native_protection_required)
        self._account_writer_lock = account_writer_lock
        self.config = config
        # Always keep a registry at the final execution boundary.  Production
        # injects the auth-owned instance; direct callers get the persisted
        # project registry instead of an unguarded compatibility path.
        self.gate_registry = gate_registry or GateRegistry()
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.policy = config.policy()
        self.policy_hash = _hash(self.policy)
        self.account = None
        self.binding = None
        self.last_sequence = 0
        self._mutex = threading.RLock()
        # Injected by the shared controller before start; existing frozen
        # namespace policies and their hashes stay unchanged.
        self.account_coordinator = None
        self._started = False
        self._entries_enabled = False
        self._actual_net = {}
        self._metadata_checked_ms = None
        self._metadata_errors = []
        self._fee_rechecked_ms = {}
        self.risk_policy = DemoRiskPolicy()
        self._risk_events_loaded = False
        self._status = {"running": False, "entries_enabled": False, "status": "not_started",
                        "environment": "binance_demo", "endpoint_host": HOST,
                        "strategy_id": config.strategy_id, "demo_policy_hash": self.policy_hash,
                        "safety_runtime_required": self.safety_runtime_required,
                        "acceptance_eligible": False,
                        "execution_safety_mode": ("authoritative_runtime_required"
                            if self.safety_runtime_required else "legacy_research_ineligible"),
                        "live_enabled": False, "hypothesis_status": "forward_research",
                        "seconds_hypothesis_tested": False,
                        "experiment_scope": "selected_candle_strategy_execution_only",
                        "commission_source": "actual_exchange_fills_only",
                        "comparison_scope": self.policy["comparison_scope"]}
        # Publish only complete cycle states.  HTTP status reads can then fall
        # back to the last coherent snapshot while a polling cycle holds the
        # service mutex around exchange requests.
        self._status_snapshot = (copy.deepcopy(self._status), self.clock_ms())

    def _gate_enabled(self, key: str) -> bool:
        return bool(self.gate_registry.is_enabled(key))

    def _require_gate(self, key: str) -> None:
        if not self._gate_enabled(key):
            raise RuntimeError(f"{key} is disabled")

    def _entry_gates_open(self) -> bool:
        return all(self._gate_enabled(key) for key in (
            "execution.demo_enabled",
            "execution.trading_enabled",
            "execution.entries_enabled",
        ))

    def _evidence(self, signal_id, fingerprint=None):
        return {"strategy_id": self.config.strategy_id, "signal_id": str(signal_id),
                "rule_hash": self.account["rule_hash"],
                "execution_hash": self.account["execution_hash"],
                "input_fingerprint": fingerprint or self.binding["input_fingerprint"],
                "demo_policy_hash": self.policy_hash,
                "cannot_attribute_full_portfolio_returns": True}

    def _record(self, stage, signal_id, payload, *, fingerprint=None, now=None):
        return self.store.append_comparison({**self._evidence(signal_id, fingerprint),
                                             **copy.deepcopy(payload)}, stage=stage,
                                            observed_ms=self.clock_ms() if now is None else now)

    def _account_lock(self):
        if self.account_coordinator is not None:
            return self.account_coordinator.lock
        return self._account_writer_lock if self._account_writer_lock is not None else nullcontext()

    def _safety_denial(self, event, now):
        self._status["safety_runtime_reason"] = "safety_runtime_unavailable"
        try:
            self._record("entry_denied", event["event_id"], {
                "reason": "safety_runtime_unavailable", "pair": event["payload"]["pair"],
                "reason_zh": "缺少权威安全运行时，拒绝新增风险并继续自有减仓与对账"},
                fingerprint=event["data_fingerprint"], now=now)
        except Exception as error:
            self._status["safety_runtime_audit_error"] = type(error).__name__
            LOGGER.error("缺少权威安全运行时且拒绝审计未提交：账户=%s 错误类型=%s；继续已有仓位保护",
                         self.config.virtual_account_key, type(error).__name__)

    def _direct_signal_source(self):
        return self.account["definition"].get("signal_source") == BURST_SIGNAL_SOURCE

    def _reference_evidence(self, candle):
        evidence = signal_reference_evidence(candle, self.account["execution"]["timeframe"])
        if self._direct_signal_source():
            evidence["reference_comparison_scope"] = "demo_vs_live_database_signal_includes_environment_and_latency"
            if evidence["reference_source"] is not None:
                evidence["reference_source"] = BURST_SIGNAL_SOURCE
        return evidence

    def start(self, *, entries_enabled=None):
        with self._account_lock(), self._mutex:
            if self._started:
                return self.status()
            self._require_gate("execution.demo_enabled")
            now = _stamp(self.clock_ms())
            self.account = self.paper.account(self.config.strategy_id)
            execution = self.account["execution"]
            if execution.get("execution_enabled") is False:
                raise ValueError("paper account is blocked")
            if execution.get("risk_sizing_mode") != "entry_atr":
                raise ValueError("Demo MVP requires a frozen single-leg ATR risk definition")
            definition = self.account["definition"]
            if (definition.get("paired_atr_stop_policy")
                    or execution.get("risk_sizing_mode") == "entry_pair_atr"):
                raise ValueError("atomic pair execution is outside this Demo MVP")
            pairs = execution.get("execution_universe") or []
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError("invalid paper execution universe")
            if self.store.virtual_account_key != self.config.virtual_account_key:
                raise ValueError("Demo ledger account mapping mismatch")
            existing = self.store.get_binding()
            expected = {"strategy_id": self.config.strategy_id, "signal_id": "binding",
                        "rule_hash": self.account["rule_hash"],
                        "execution_hash": self.account["execution_hash"],
                        "input_fingerprint": _hash(definition),
                        "demo_policy_hash": self.policy_hash, "demo_policy": self.policy}
            if existing:
                # Some stores return the immutable observation wrapper.
                existing = existing.get("payload", existing)
                for key in expected:
                    if existing.get(key) != expected[key]:
                        raise ValueError("Demo account is already bound to another identity or policy")
                self.binding = existing
                checkpoints = self.store.list_comparisons(stage="runner_checkpoint", limit=1)
                self.last_sequence = int((checkpoints[0].get("payload", checkpoints[0])
                                          if checkpoints else existing).get("last_sequence_id", 0))
            else:
                self.last_sequence = self.paper.latest_sequence(self.config.strategy_id)
                self.binding = {**expected, "forward_boundary_ms": now,
                                "last_sequence_id": self.last_sequence,
                                "strategy_source_initially_flat" if self._direct_signal_source() else "paper_initially_flat":
                                    not bool(self.account["state"].get("positions"))}
                self.store.bind_account(self.binding)
            self._load_risk_events()
            self._started = True
            self._entries_enabled = (
                self.config.trading_enabled and entries_enabled is not False
                and self._entry_gates_open()
            )
            self._status.update(running=True, entries_enabled=self._entries_enabled,
                                status="observing" if self._entries_enabled else "read_only",
                                forward_boundary_ms=self.binding["forward_boundary_ms"],
                                rule_hash=self.account["rule_hash"],
                                execution_hash=self.account["execution_hash"],
                                signal_source=definition.get("signal_source") or "paper_strategy_simulation_events",
                                actual_stop_execution_mode=ACTUAL_STOP_EXECUTION_MODE)
            self.cycle()
            return self.status()

    def enable_entries(self):
        with self._account_lock(), self._mutex:
            self._require_gate("execution.demo_enabled")
            self._require_gate("execution.trading_enabled")
            self._require_gate("execution.entries_enabled")
            if not self._started or not self.config.trading_enabled:
                raise RuntimeError("human Demo start with trading enabled is required")
            self._entries_enabled = True
            self._status["entries_enabled"] = True
            return self.cycle()

    def status(self):
        acquired = self._mutex.acquire(blocking=False)
        try:
            if acquired:
                snapshot = copy.deepcopy(self._status)
                published_ms = self._status_snapshot[1]
            else:
                published_snapshot = self._status_snapshot
                snapshot = copy.deepcopy(published_snapshot[0])
                published_ms = published_snapshot[1]
        finally:
            if acquired:
                self._mutex.release()
        age_ms = 0 if acquired else max(0, self.clock_ms() - published_ms)
        snapshot.update(status_snapshot_stale=not acquired,
                        status_snapshot_age_ms=age_ms,
                        status_lock_busy=not acquired)
        return snapshot

    def _publish_status_snapshot(self):
        """Publish a complete state while the caller owns ``_mutex``."""
        self._status_snapshot = (copy.deepcopy(self._status), self.clock_ms())

    def _load_risk_events(self):
        """读取失败时关闭入口并保留内存硬失败，后续仍执行仓位保护。"""
        try:
            checker = getattr(self.risk_store, "check_schema", None)
            if callable(checker):
                checker()
            loader = getattr(self.risk_store, "risk_events", None)
            if not callable(loader):
                raise TypeError("风险事件存储未实现")
            rows = loader()
            if not isinstance(rows, (list, tuple)):
                raise TypeError("风险事件读取结果格式无效")
            self.risk_policy = DemoRiskPolicy.from_events(rows)
        except Exception as exc:
            self._risk_load_error = type(exc).__name__
            LOGGER.error("Demo 风险历史读取失败：账户=%s 错误类型=%s；停止新增风险并继续仓位保护",
                         self.config.virtual_account_key, self._risk_load_error)
            return False
        self._risk_load_error = None
        self._risk_events_loaded = True
        return True

    def _validate_execution_config(self, mode, actual_config):
        """只核对交易所事实，拒绝时保留已有仓位的减仓通道。"""
        from core.demo.policy.demo_account_policy import DemoAccountPolicyError, validate_demo_account_policy
        try:
            self._status["account_policy"] = validate_demo_account_policy(
                self.account["execution"], mode, actual_config)
        except DemoAccountPolicyError as exc:
            self._status["account_policy"] = {"status": "blocked", "reason": exc.code}
            return [exc.code]
        if self.native_protection_required:
            try:
                capabilities = self.adapter.protection_capabilities()
                self._status["protection_capabilities"] = capabilities
                if not isinstance(capabilities, dict) or capabilities.get("acceptance_eligible") is not True:
                    return ["demo_native_protection_unverified"]
            except Exception:
                return ["demo_native_protection_unverified"]
        return []

    def _observe_risk(self, balance, positions, now):
        """用账户净值证据评估门禁；现金流或费用证据不全时立即锁住新开仓。"""
        del positions  # 仓位保护仍由账本净成交量处理，不能由余额快照替代。
        # 共享 writer 在同一账户锁内逐轮刷新，吸收其它策略已经提交的
        # 风险；本地待提交事件未落库时先保留重试，不能被旧快照覆盖。
        refresh = self._shared_risk_store and not self.risk_policy.pending_events()
        loaded = self._load_risk_events() if refresh else (
            self._risk_events_loaded or self._load_risk_events())
        observed_ms = now
        snapshot_valid = True
        if isinstance(balance, dict) and balance.get("as_of_ms") is not None:
            try:
                observed_ms = _stamp(balance["as_of_ms"])
                snapshot_valid = (0 <= now - observed_ms <= 5_000
                                  and (observed_ms + 28_800_000) // 86_400_000
                                  == (now + 28_800_000) // 86_400_000)
            except (ValueError, TypeError, ArithmeticError):
                snapshot_valid = False
        complete = bool(
            loaded and snapshot_valid and isinstance(balance, dict)
            and balance.get("data_complete") is True
            and balance.get("funding_fee_complete") is True
            and balance.get("cumulative_external_net_flow_usdt") is not None
            and balance.get("margin_balance") is not None
        )
        if (not loaded or not snapshot_valid or not isinstance(balance, dict)
                or balance.get("margin_balance") is None):
            state = self.risk_policy.status(now)
            state["evidence_complete"] = False
            state["daily_pnl_usdt"] = None
            if state["entries_mode"] == "enabled":
                state["entries_mode"] = "blocked_evidence_incomplete"
            if not loaded:
                state["risk_event_persistence_error"] = self._risk_load_error
        else:
            opening = balance.get("risk_day_opening")
            opening_invalid = False
            if opening is not None:
                try:
                    if not isinstance(opening, dict) or opening.get("data_complete") is not True:
                        raise ValueError("日初证据不完整")
                    opening_ms = _stamp(opening["timestamp_ms"])
                    if opening_ms > now:
                        raise ValueError("日初证据来自未来")
                    self.risk_policy.record_day_opening(
                        timestamp_ms=opening_ms, net_equity_usdt=opening["net_equity_usdt"],
                        cumulative_external_net_flow_usdt=opening["cumulative_external_net_flow_usdt"],
                        event_id=opening.get("event_id"))
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    complete = False
                    opening_invalid = True
            try:
                state = self.risk_policy.observe_equity(
                    timestamp_ms=observed_ms,
                    net_equity_usdt=balance["margin_balance"],
                    cumulative_external_net_flow_usdt=balance.get("cumulative_external_net_flow_usdt"),
                    data_complete=complete,
                    event_id=balance.get("risk_observation_id"),
                )
                # 事实使用快照时间，门禁使用当前处理时间，避免改写事实
                # 时间来获得新鲜度或跨日放行。
                state = self.risk_policy.status(now)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                # 坏金额或冲突快照只能关闭入口，不能让整个周期提前退出而
                # 跳过已确认持仓的 reduce-only 风险保护。已确认硬失败保留。
                state = self.risk_policy.status(now)
                state.update(evidence_complete=False, daily_pnl_usdt=None,
                             risk_snapshot_error="invalid_equity_evidence")
                if state["entries_mode"] == "enabled":
                    state["entries_mode"] = "blocked_evidence_incomplete"
            if opening_invalid:
                state["risk_day_opening_error"] = "invalid_day_opening_evidence"
            events = self.risk_policy.pending_events()
            if events:
                writer = getattr(self.risk_store, "append_risk_events", None)
                if not callable(writer):
                    if state["entries_mode"] == "enabled":
                        state["entries_mode"] = "blocked_evidence_incomplete"
                    state["risk_event_persistence_error"] = "risk_event_store_unavailable"
                else:
                    try:
                        writer(events)
                        self.risk_policy.acknowledge_events(
                            event["event_id"] for event in events
                        )
                    except Exception as exc:
                        if state["entries_mode"] == "enabled":
                            state["entries_mode"] = "blocked_evidence_incomplete"
                        state["risk_event_persistence_error"] = type(exc).__name__
        mode = state["entries_mode"]
        previous = self._status.get("risk_policy", {})
        self._status["risk_policy"] = state
        self._status["risk_alert"] = None if mode == "enabled" else (
            "risk_evidence_incomplete" if mode == "blocked_evidence_incomplete" else mode
        )
        if mode != "enabled":
            self._entries_enabled = False
            self._status["entries_enabled"] = False
        if (previous.get("entries_mode"), previous.get("hard_failure"),
                previous.get("risk_event_persistence_error")) != (
                mode, state.get("hard_failure"), state.get("risk_event_persistence_error")):
            LOGGER.warning("Demo 风控状态变化：账户=%s 时间毫秒=%s 北京日期=%s 状态=%s "
                           "日损=%s 阶段回撤=%s 冷却截止=%s 证据完整=%s 持久化错误=%s",
                           self.config.virtual_account_key, now, state["bjt_day"], mode,
                           state["daily_loss_usdt"], state["stage_drawdown_usdt"],
                           state["cooldown_until_ms"], state["evidence_complete"],
                           state.get("risk_event_persistence_error"))
        return state

    def _apply_risk_actions(self, state, now):
        """风险锁持续撤入口并减仓；提交请求本身不代表已完成对账。"""
        mode = state["entries_mode"]
        if mode == "enabled":
            return
        self._reconcile(now, cancel_entries=True)
        if mode in {"lock_until_reconciled", "terminated"}:
            reason = "account_risk_" + mode
            self._flatten_owned(now, reason)
            LOGGER.warning("Demo 账户风险退出：账户=%s 时间毫秒=%s 原因=%s；"
                           "继续撤销入口并仅减仓，等待交易所事实与对账确认",
                           self.config.virtual_account_key, now, reason)

    def pause_entries_without_cycle(self):
        """只关闭本地入口并发布暂停状态；对账和自有保护留给下一轮周期。"""
        with self._account_lock(), self._mutex:
            self._entries_enabled = False
            self._status.update(entries_enabled=False, status="paused_protecting")
            self._publish_status_snapshot()
            return self.status()

    def stop(self, *, flatten=False):
        """Pause entries; retain polling/risk protection until all owned exposure closes."""
        with self._account_lock(), self._mutex:
            self._entries_enabled = False
            self._status.update(entries_enabled=False, status="paused_protecting")
            if self._started:
                now = self.clock_ms()
                self.cycle(now)
                if flatten and self.config.trading_enabled:
                    self._flatten_owned(now, "human_demo_flatten")
                self.cycle(now)
            return self.status()

    def _orders(self):
        return self.store.runner_orders()

    @staticmethod
    def _intent(row):
        return row.get("intent_payload") or row.get("intent") or row.get("raw", {}).get("intent") or row.get("raw", {})

    def _net(self):
        result = self.store.net_fill_positions()
        if isinstance(result, dict):
            return {pair: _decimal(qty) for pair, qty in result.items() if _decimal(qty)}
        return {row["pair"]: _decimal(row["signed_quantity"]) for row in result
                if _decimal(row["signed_quantity"])}

    def _fills(self, row, now):
        exchange_id = row.get("exchange_order_id")
        if not exchange_id:
            return
        trades = self.adapter.fetch_trades(row["pair"], order_id=str(exchange_id), limit=1000)
        from_id = None
        for _ in range(1000):
            for fill in trades:
                if str(fill.get("order_id")) == str(exchange_id):
                    self.store.record_fill(row["client_id"], {**fill, "observed_ms": now})
            confirmed = sum((_decimal(fill["quantity"]) for fill in self.store.runner_fills()
                             if fill["client_id"] == row["client_id"]), Decimal(0))
            if confirmed >= _decimal(row["filled_quantity"]):
                return
            if not trades:
                self._status["reconciliation_alert"] = "filled_quantity_reconciliation_incomplete"
                self.store.append_reconciliation(row["client_id"],
                    {"confirmed_exchange_quantity": str(row["filled_quantity"]),
                     "recorded_fill_quantity": str(confirmed), "fill_complete": False}, observed_ms=now)
                return
            next_id = max(int(fill["fill_id"]) for fill in trades) + 1
            if from_id is not None and next_id <= from_id:
                raise RuntimeError("Demo fill pagination failed to advance")
            from_id = next_id
            # Binance does not document combining fromId with orderId/time.
            # Page the symbol stream and retain only the already-owned order.
            trades = self.adapter.fetch_trades(row["pair"], from_id=from_id, limit=1000)
        raise RuntimeError("Demo fill pagination limit reached")

    def _reconcile(self, now, *, cancel_entries=False):
        for row in self._orders():
            try:
                self._reconcile_order(row, now, cancel_entries=cancel_entries)
            except Exception as exc:
                self._status["reconciliation_alert"] = type(exc).__name__
                # A broken unrelated lookup must not suppress owned protection.
                continue

    def _reconcile_order(self, row, now, *, cancel_entries=False):
            client_id = row["client_id"]
            status = row["status"]
            if status == "intent" and not row.get("reduce_only"):
                expires = int(self._intent(row).get("expires_ms", row["created_ms"] + self.config.entry_order_ttl_ms))
                if cancel_entries or now >= expires:
                    self.store.abandon_unclaimed_order(client_id, "entries_paused" if cancel_entries else "entry_ttl", observed_ms=now)
                    return
            self.adapter.authorize_owned_client_id(client_id)
            existing_fills = [fill for fill in self.store.runner_fills() if fill["client_id"] == client_id]
            filled = sum((_decimal(fill["quantity"]) for fill in existing_fills), Decimal(0))
            fee_pending = any(fill.get("commission") is None or fill.get("commission_asset") is None
                              or fill.get("commission_conflict") or fill.get("realized_pnl") is None
                              or fill.get("is_maker") is None
                              for fill in existing_fills)
            fee_due = fee_pending and (now < row["created_ms"] + 600_000
                                       or now - self._fee_rechecked_ms.get(client_id, 0) >= 60_000)
            needs_lookup = (status not in TERMINAL or filled != _decimal(row["filled_quantity"])
                            or fee_due)
            # Query terminal orders too: commissions may arrive after order closure.
            order = None
            if needs_lookup:
                self._fee_rechecked_ms[client_id] = now
                order = self.adapter.fetch_order_by_client_id(row["pair"], client_id)
            if order:
                row = self.store.record_order_observation(client_id, {**order, "observed_ms": now})
                self._fills(row, now)
            if status in ("submitting", "unknown") and not order:
                self._status["submission_unknown"] = True
                # A timeout / absent lookup is NEVER permission to submit again.
                self.store.record_absent_submission_lookup(
                    client_id, "client_id_lookup_absent", observed_ms=now)
                return
            intent = self._intent(row)
            expires = int(intent.get("expires_ms", row["created_ms"] + self.config.entry_order_ttl_ms))
            is_entry = not row.get("reduce_only")
            if (self.config.trading_enabled and is_entry and row["status"] not in TERMINAL
                    and row.get("exchange_order_id") and (cancel_entries or now >= expires)):
                canceled = self.adapter.cancel_order(row["pair"], row["exchange_order_id"],
                                                      client_order_id=client_id)
                self.store.record_order_observation(client_id, {**canceled, "observed_ms": now})
                # A cancellation acknowledgement does not erase a concurrent partial fill.
                after = self.adapter.fetch_order_by_client_id(row["pair"], client_id)
                if after:
                    row = self.store.record_order_observation(client_id, {**after, "observed_ms": now})
                self._fills(row, now)
                self._record("entry_expiry", row["signal_id"],
                             {"client_id": client_id, "filled_quantity": str(row["filled_quantity"]),
                              "non_fill": _decimal(row["filled_quantity"]) == 0,
                              "cancellation_reason": "paused" if cancel_entries else "entry_ttl"}, now=now)

    def _ownership_conflicts(self, positions, open_orders):
        if self.account_coordinator is not None:
            return self.account_coordinator.ownership_conflicts(
                positions, open_orders, namespace=self.config.virtual_account_key)
        net = self._net()
        actual = {}
        conflicts = []
        for position in positions:
            qty = _decimal(position.get("signed_qty", 0))
            if qty:
                pair = position.get("pair") or position.get("symbol") or "unknown_symbol"
                if position.get("position_side", "BOTH") != "BOTH":
                    conflicts.append("hedge_mode_position")
                actual[pair] = actual.get(pair, Decimal(0)) + qty
        for pair in set(net) | set(actual):
            if net.get(pair, Decimal(0)) != actual.get(pair, Decimal(0)):
                conflicts.append("unowned_or_unreconciled_position:" + pair)
        known = {row["client_id"] for row in self._orders()}
        if any(order.get("client_id") not in known for order in open_orders):
            conflicts.append("unowned_open_order")
        for row in self._orders():
            if row["status"] in ("submitting", "unknown"):
                conflicts.append("unknown_submission:" + row["pair"])
        return conflicts

    @staticmethod
    def _conflicts_block_pair(conflicts, pair):
        """Keep pair-scoped unknown submissions from blocking other pairs."""
        for conflict in conflicts:
            if conflict == "unknown_submission":
                # Legacy/unscoped callers retain conservative account-wide
                # behavior. Normal runner cycles use the pair-qualified form.
                return True
            if conflict.startswith("unknown_submission:"):
                if conflict.partition(":")[2] == pair:
                    return True
                continue
            return True
        return False

    def _finalize_absent_submissions(self, now, positions, open_orders, *,
                                     open_orders_snapshot_available):
        """Close only old unknowns after fresh exchange snapshots are flat."""
        if not open_orders_snapshot_available:
            return False
        actual = {}
        unidentifiable_position = False
        for position in positions:
            pair = position.get("pair") or position.get("symbol")
            quantity = _decimal(position.get("signed_qty", 0))
            if pair:
                actual[pair] = actual.get(pair, Decimal(0)) + quantity
            elif quantity:
                # Do not treat a position with an unrecognized symbol as a
                # flat account merely because it cannot be keyed locally.
                unidentifiable_position = True
        open_clients = {order.get("client_id") for order in open_orders}
        finalized = False
        for row in self._orders():
            if row.get("status") not in {"submitting", "unknown"}:
                continue
            pair = row.get("pair")
            result = self.store.finalize_absent_submission(
                row["client_id"], observed_ms=now,
                exchange_position_flat=(not unidentifiable_position
                                        and not actual.get(pair, Decimal(0))),
                exchange_open_order_absent=row["client_id"] not in open_clients)
            if result and result.get("status") == ABSENT_LOOKUP_TERMINAL_STATUS:
                finalized = True
        return finalized

    def _submit(self, intent, *, protective=False, reservation=None, context_id=None):
        if not protective and self.safety_runtime_required and (
                self.safety_runtime is None or reservation is None):
            self._safety_denial({"event_id": intent["signal_id"],
                "data_fingerprint": intent["input_fingerprint"],
                "payload": {"pair": intent["pair"]}}, self.clock_ms())
            return None
        if self.account_coordinator is not None and not protective:
            denied = self.account_coordinator.entry_denial(self.config.virtual_account_key, intent["pair"])
            if denied:
                self._record("entry_denied", intent["signal_id"],
                             {"reason": denied, "pair": intent["pair"]})
                return None
        existing = self.store.get_order(intent["client_id"])
        if reservation is not None:
            if (protective or self.safety_runtime is None or reservation.get("accepted") is not True
                    or not isinstance(reservation.get("order"), dict)
                    or reservation["order"].get("client_id") != intent["client_id"]
                    or not reservation["order"].get("risk_reservation_decision_id")):
                raise ValueError("安全预占订单身份不匹配")
            if existing is None:
                raise ValueError("安全预占订单尚未提交到策略账本")
        if existing is not None:
            # Crash recovery may repeat a source event at a later clock time.
            # Its frozen intent wins; never rebuild expiry/sizing or retry it.
            if (existing["strategy_id"] != intent["strategy_id"]
                    or existing["signal_id"] != intent["signal_id"]
                    or existing["rule_hash"] != intent["rule_hash"]
                    or existing["execution_hash"] != intent["execution_hash"]):
                raise ValueError("persisted Demo client identity mismatch")
            if existing["status"] != "intent":
                return existing
            row = existing
        else:
            if self.account_coordinator is None:
                row, _ = self.store.reserve_order(intent)
            else:
                from core.demo.storage.demo_store import DemoPairOwnershipError
                try:
                    row, _ = self.store.reserve_order(intent, exclusive_pair=True)
                except DemoPairOwnershipError as exc:
                    self._record("protection_denied" if protective else "entry_denied", intent["signal_id"],
                                 {"reason": exc.reason, "pair": intent["pair"]})
                    if protective:
                        self._status["risk_alert"] = "shared_pair_ownership_unverified"
                    return None
        if not self.config.trading_enabled or not self._gate_enabled("execution.trading_enabled"):
            return row
        if not protective and (not self._entries_enabled or
                               not self._entry_gates_open()):
            return row
        claimed = (self.safety_runtime.claim_entry(self, row, context_id=context_id, now_ms=self.clock_ms())
                   if reservation is not None else self.store.claim_submission(
                       row["client_id"], claimed_ms=self.clock_ms()))
        if not claimed:
            return row
        try:
            if protective:
                order = self.adapter.submit_market_order(row["pair"], row["side"], row["quantity"],
                    row["client_id"], reduce_only=True)
            else:
                order = self.adapter.submit_limit_order(row["pair"], row["side"], row["quantity"],
                    row["price"], row["client_id"], post_only=True, reduce_only=False)
        except Exception as exc:
            # Guard/validation failures did not send a request; exchange rejection
            # is definite.  Every other post-claim outcome is ambiguous.
            kind = getattr(exc, "error_kind", "unknown")
            exchange_kind = getattr(exc, "exchange_error_kind", None)
            if kind in ("validation", "safety", "rejected", "exchange_rejected", "invalid_order"):
                self.store.record_order_observation(row["client_id"],
                    {"status": "rejected", "updated_ms": self.clock_ms(),
                     # Keep exchange subtype in the comparison/audit event
                     # below; the order raw projection remains generic.
                     "raw": {"error_kind": kind, "error_type": type(exc).__name__}})
            else:
                if reservation is not None:
                    self.safety_runtime.mark_unknown(row["client_id"], type(exc).__name__,
                                                     observed_ms=self.clock_ms())
                else:
                    self.store.mark_submission_unknown(row["client_id"], type(exc).__name__,
                                                        observed_ms=self.clock_ms())
            self._record("submission_error", row["signal_id"],
                         {"client_id": row["client_id"], "error_kind": kind,
                          "exchange_error_kind": exchange_kind,
                          "error_type": type(exc).__name__, "protective": protective})
            self._status["last_error"] = "Demo submission " + kind
            return row
        return self.store.record_order_observation(row["client_id"],
                                                   {**order, "observed_ms": self.clock_ms()})

    def _base_intent(self, event, pair, side, role, qty, price, now, *, raw=None):
        signal_id = str(event["event_id"])
        from core.demo.exchange.binance.binance_demo_adapter import stable_client_order_id
        client_id = stable_client_order_id(self.config.virtual_account_key + ":" + self.config.strategy_id,
                                           signal_id, pair, side, role)
        return {**self._evidence(signal_id, event["data_fingerprint"]),
                "client_id": client_id, "intent_key": role + ":" + pair,
                "pair": pair, "side": side, "order_type": "market" if role == "exit" else "limit",
                "quantity": str(qty), "price": str(price) if price else None,
                "reduce_only": role == "exit", "time_in_force": None if role == "exit" else "GTX",
                "signal_ms": int(event.get("candle_ms") or now), "created_ms": now,
                "endpoint_host": HOST, "raw": {
                    **(raw or {}), "actual_stop_execution_mode": ACTUAL_STOP_EXECUTION_MODE,
                    "frozen_source_stop_policy": self.account["execution"].get("stop_policy")}}

    def _exit(self, pair, qty, reason, signal_id, now, fingerprint=None, *, reference_candle=None):
        actual = self._actual_net.get(pair, Decimal(0))
        if qty and self.account_coordinator is not None and not self.account_coordinator.exit_allowed(
                self.config.virtual_account_key, pair, actual):
            self._status["risk_alert"] = "shared_pair_ownership_unverified"
            self._record("protection_denied", signal_id,
                         {"reason": "shared_pair_ownership_unverified", "pair": pair}, now=now)
            return
        if actual * qty <= 0:
            qty = Decimal(0)
        else:
            qty = min(abs(qty), abs(actual)) * (1 if qty > 0 else -1)
        if not qty or not self.config.trading_enabled:
            return
        # Do not create another market exit while an earlier one is unresolved.
        if any(row["pair"] == pair and row.get("reduce_only") and row["status"] not in TERMINAL
               for row in self._orders()):
            return
        event = {"event_id": signal_id, "data_fingerprint": fingerprint or self.binding["input_fingerprint"],
                 "candle_ms": now}
        intent = self._base_intent(event, pair, "sell" if qty > 0 else "buy", "exit", abs(qty),
                                   None, now, raw={"exit_reason": reason, "demo_policy_hash": self.policy_hash,
                                       "submitted_limit_price": None, "reference_price": None,
                                       **self._reference_evidence(reference_candle)})
        progress = [[row["client_id"], str(row["filled_quantity"])] for row in self._orders()
                    if row["pair"] == pair and row.get("reduce_only") and row["status"] in TERMINAL]
        batch = _hash(sorted(progress))[:16]
        from core.demo.exchange.binance.binance_demo_adapter import stable_client_order_id
        intent["client_id"] = stable_client_order_id(self.config.virtual_account_key + ":" + self.config.strategy_id,
            str(signal_id), pair, intent["side"], "exit:" + batch)
        intent["intent_key"] += ":" + batch
        self._submit(intent, protective=True)

    def _flatten_owned(self, now, reason):
        for pair, qty in self._net().items():
            self._exit(pair, qty, reason, _hash([reason, pair, now]), now)

    def _protect(self, now):
        # Protection uses Demo's actual entry fill, never the paper fill price.
        for pair, qty in self._net().items():
            orders = [row for row in self._orders() if row["pair"] == pair
                      and not row.get("reduce_only") and _decimal(row.get("filled_quantity", 0)) > 0]
            if not orders:
                self._status["risk_alert"] = "owned_demo_position_entry_metadata_unavailable"
                continue
            row = max(orders, key=lambda order: order["created_ms"])
            intent = self._intent(row)
            max_hold_ms = (self.account["execution"].get("max_hold_ms")
                if self._direct_signal_source() else None)
            if max_hold_ms is not None:
                if isinstance(max_hold_ms, bool) or int(max_hold_ms) != max_hold_ms or max_hold_ms <= 0:
                    raise ValueError("invalid frozen burst maximum hold")
                actual_fills = [fill for fill in self.store.runner_fills() if fill["client_id"] == row["client_id"]]
                first_fill_ms = min((int(fill["timestamp_ms"]) for fill in actual_fills), default=None)
                if first_fill_ms is not None and now >= first_fill_ms + max_hold_ms:
                    # Time protection is anchored to a real Demo fill. Missing
                    # signal candles must not prevent this owned reduction.
                    self._reconcile(now, cancel_entries=True)
                    self._exit(pair, self._net().get(pair, Decimal(0)), "burst_max_hold_from_actual_fill",
                               _hash(["demo_burst_hold", row["client_id"], first_fill_ms]), now)
                    continue
            atr, k = intent.get("entry_atr"), intent.get("risk_stop_atr_mult")
            if atr is None or k is None:
                self._status["risk_alert"] = "frozen_demo_entry_atr_unavailable"
                continue
            candle = self.paper.closed_candle(pair, self.account["execution"]["timeframe"])
            if not candle:
                self._status["risk_alert"] = "closed_candle_unavailable_for_risk_protection"
                continue
            price = row.get("average_price")
            if price is None:
                self._status["risk_alert"] = "actual_demo_entry_price_unavailable"
                continue
            direction = Decimal(1) if qty > 0 else Decimal(-1)
            stop = _decimal(price, positive=True) - direction * _decimal(k, positive=True) * _decimal(atr, positive=True)
            if (_decimal(candle["close"], positive=True) - stop) * direction <= 0:
                # Cancel any residual entry before reducing a partial position.
                self._reconcile(now, cancel_entries=True)
                current = self._net().get(pair, Decimal(0))
                self._exit(pair, current, "stop_loss_close_confirmed",
                           _hash(["demo_stop", row["client_id"], candle["timestamp"]]), now,
                           reference_candle=candle)

    def _paper_event(self, event, now, conflicts):
        if event["rule_hash"] != self.account["rule_hash"]:
            raise ValueError("paper event rule identity mismatch")
        payload = event["payload"]
        if event["event_type"] not in ("order_submitted", "order_filled", "order_cancelled",
                                        "order_rejected", "trade_closed"):
            return
        if self._direct_signal_source():
            self._record("strategy_signal", event["event_id"],
                {"strategy_event_type": event["event_type"], "strategy_event": payload,
                 "strategy_observed_ms": event["observed_at_ms"], "source_type": BURST_SIGNAL_SOURCE,
                 "paper_mirror": False}, fingerprint=event["data_fingerprint"], now=now)
        else:
            self._record("paper_event", event["event_id"],
                         {"paper_event_type": event["event_type"], "paper_event": payload,
                          "paper_observed_ms": event["observed_at_ms"],
                          "paper_next_open_is_proxy": True}, fingerprint=event["data_fingerprint"], now=now)
        if event["event_type"] != "order_submitted":
            return
        pair = payload["pair"]
        if pair not in self.account["execution"]["execution_universe"] or payload.get("atomic"):
            raise ValueError("Demo MVP refuses unknown or atomic execution legs")
        net = self._net().get(pair, Decimal(0))
        if payload["kind"] == "exit":
            self._reconcile(now, cancel_entries=True)
            try:
                reference_candle = self.paper.closed_candle(pair, self.account["execution"]["timeframe"],
                                                            int(payload["signal_candle_ms"]))
            except Exception:
                # Missing telemetry must never become an execution gate.
                reference_candle = None
            self._exit(pair, self._net().get(pair, Decimal(0)), payload.get("reason",
                       "strategy_exit" if self._direct_signal_source() else "paper_exit"),
                       event["event_id"], now, event["data_fingerprint"], reference_candle=reference_candle)
            return
        denied = None
        if not self._entries_enabled:
            denied = "entries_paused_or_read_only"
        elif self._conflicts_block_pair(conflicts, pair):
            denied = "demo_account_ownership_conflict"
        elif self.account_coordinator is not None and self.account_coordinator.entry_denial(
                self.config.virtual_account_key, pair):
            denied = self.account_coordinator.entry_denial(self.config.virtual_account_key, pair)
        elif not 0 <= now - event["observed_at_ms"] <= self.config.max_signal_lag_ms:
            denied = "paper_signal_stale"
        elif event["observed_at_ms"] < self.binding["forward_boundary_ms"]:
            denied = "before_demo_forward_boundary"
        elif net or any(row["pair"] == pair and row["status"] not in TERMINAL
                        and row["signal_id"] != event["event_id"] for row in self._orders()):
            denied = "existing_demo_position_or_pending_order"
        if self.safety_runtime_required or self.safety_runtime is not None:
            # 生产必须在读取旧纸面定仓参数之前进入权威安全路径。
            if self.safety_runtime is None:
                self._safety_denial(event, now)
            elif denied:
                self._record("entry_denied", event["event_id"], {"reason": denied, "pair": pair},
                             fingerprint=event["data_fingerprint"], now=now)
            else:
                self.safety_runtime.enter(self, event, now_ms=now)
            return
        candle = self.paper.closed_candle(pair, self.account["execution"]["timeframe"],
                                          int(payload["signal_candle_ms"]))
        evidence = payload.get("evidence") or {}
        atr = evidence.get("entry_atr", evidence.get("atr"))
        k = (self.account["definition"].get("params") or self.account["definition"].get("params_frozen") or {}).get("risk_stop_atr_mult")
        if candle is None or atr is None or k is None:
            denied = denied or "signal_candle_or_frozen_atr_unavailable"
        if self._direct_signal_source():
            reference_ms = self._reference_evidence(candle)["reference_timestamp_ms"]
            if reference_ms is None or reference_ms > now:
                denied = denied or "strategy_candle_not_closed_at_execution"
        if denied:
            self._record("entry_denied", event["event_id"], {"reason": denied, "pair": pair},
                         fingerprint=event["data_fingerprint"], now=now)
            return
        price = _decimal(candle["close"], positive=True)
        reference_evidence = self._reference_evidence(candle)
        atr, k = _decimal(atr, positive=True), _decimal(k, positive=True)
        modeled_fee = _decimal(self.account["execution"]["fee_rate_per_side"])
        risk = _decimal(self.account["execution"]["max_loss_per_trade_usdt"], positive=True)
        sizing_notional = risk / (k * atr / price + 2 * modeled_fee)
        notional = min(sizing_notional, _decimal(self.config.max_notional_usdt, positive=True))
        multiplier = _decimal(payload.get("size_multiplier", 1))
        if not 0 < multiplier <= 1:
            self._record("entry_denied", event["event_id"], {"reason": "invalid_or_zero_size", "pair": pair}, now=now)
            return
        qty = notional * multiplier / price
        try:
            prepare_maker = getattr(self.adapter, "prepare_maker_limit_order", None)
            if not callable(prepare_maker):
                # Isolated adapter doubles from older tests do not expose the
                # live quote endpoint; production BinanceDemoAdapter always
                # takes the guarded maker path above.
                prepared = self.adapter.prepare_limit_order(
                    pair, payload["buy_sell"], str(qty), str(price))
                prepared = {**prepared, "reference_price": str(price),
                            "quote_adjustment_reason": "legacy_adapter"}
            else:
                prepared = prepare_maker(pair, payload["buy_sell"], str(qty), str(price))
            quote_metadata = {key: prepared.get(key) for key in (
                "reference_price", "bid_price", "ask_price", "quote_timestamp_ms",
                "quote_request_latency_ms", "quote_adjustment_reason",
                "quote_adjustment_applied", "limit_deviation_bps", "book_at_submit",
                "limit_policy")}
            qty, price = _decimal(prepared["quantity"], positive=True), _decimal(prepared["price"], positive=True)
            if qty * price > _decimal(self.config.max_notional_usdt, positive=True):
                # A sell quote can move above the paper reference.  Reduce
                # quantity to the cap rather than changing the maker price.
                capped = _decimal(self.config.max_notional_usdt, positive=True) / price
                capped_prepared = self.adapter.prepare_limit_order(
                    pair, payload["buy_sell"], str(capped), str(price))
                qty, price = _decimal(capped_prepared["quantity"], positive=True), _decimal(capped_prepared["price"], positive=True)
            if qty * price > _decimal(self.config.max_notional_usdt, positive=True):
                raise ValueError("quantized order exceeds Demo notional cap")
        except Exception as exc:
            self._record("entry_denied", event["event_id"],
                         {"reason": "demo_exchange_precision_or_minimum", "pair": pair,
                          "error_type": type(exc).__name__}, now=now)
            return
        intent = self._base_intent(event, pair, payload["buy_sell"], "entry", qty, price, now,
            raw={"strategy_signal" if self._direct_signal_source() else "paper_signal": payload,
                 "demo_policy_hash": self.policy_hash,
                 "entry_atr": str(atr), "risk_stop_atr_mult": str(k),
                 # ``reference_price`` remains the historical submitted-price
                 # alias. Preserve the unadjusted signal price separately.
                 "reference_price": str(price),
                 "quote_reference_price": quote_metadata.get("reference_price"),
                 "submitted_limit_price": str(price),
                 "quote_bid_price": quote_metadata.get("bid_price"),
                 "quote_ask_price": quote_metadata.get("ask_price"),
                 "quote_timestamp_ms": quote_metadata.get("quote_timestamp_ms"),
                 "quote_request_latency_ms": quote_metadata.get("quote_request_latency_ms"),
                 "quote_adjustment_reason": quote_metadata.get("quote_adjustment_reason"),
                 "quote_adjustment_applied": quote_metadata.get("quote_adjustment_applied"),
                 "limit_deviation_bps": quote_metadata.get("limit_deviation_bps"),
                 "book_at_submit": quote_metadata.get("book_at_submit"),
                 "limit_policy": quote_metadata.get("limit_policy"),
                 **reference_evidence, "expires_ms": now + self.config.entry_order_ttl_ms,
                 "sizing_modeled_fee_per_side": str(modeled_fee), "sizing_notional_proxy": str(sizing_notional),
                 "actual_fee_unknown_until_fill": True})
        self._submit(intent)

    def cycle(self, now_ms=None):
        with self._account_lock(), self._mutex:
            if not self._started:
                raise RuntimeError("Demo runner must be explicitly started")
            now = _stamp(self.clock_ms() if now_ms is None else now_ms)
            self._status.update(last_cycle_ms=now, last_error=None, submission_unknown=False,
                                submission_unknown_terminalized=False,
                                risk_alert=None, reconciliation_alert=None)
            try:
                frozen = self.paper.account(self.config.strategy_id)
                if frozen["rule_hash"] != self.account["rule_hash"] or frozen["execution_hash"] != self.account["execution_hash"]:
                    raise ValueError("frozen paper identity changed")
                self._reconcile(now, cancel_entries=not self._entries_enabled)
                positions = self.adapter.fetch_positions()
                self._actual_net = {position["pair"]: _decimal(position["signed_qty"])
                                    for position in positions if position.get("pair") in
                                    {"BTC/USDT:USDT", "ETH/USDT:USDT", "TRX/USDT:USDT"}
                                    and _decimal(position["signed_qty"])}
                self.store.append_position_snapshot({"positions": positions, "demo_policy_hash": self.policy_hash}, observed_ms=now)
                # Wallet and open-order snapshots are entry gates. Their failure
                # cannot suppress reduction of an already verified owned position.
                entry_snapshot_errors = []
                if self._metadata_checked_ms is None or now - self._metadata_checked_ms >= 60_000:
                    self._metadata_errors = []
                    try:
                        mode = self.adapter.fetch_position_mode()
                        actual_config = self.adapter.fetch_symbol_config()
                        self._status.update(account_mode=mode, actual_symbol_config=actual_config,
                            paper_leverage=self.account["execution"].get("leverage"),
                            leverage_comparison_scope="actual_demo_config_not_automatically_set_to_paper")
                        if mode["hedged"]:
                            self._metadata_errors.append("demo_hedge_mode_unsupported")
                        supported_config = {row["pair"] for row in actual_config
                                            if row.get("pair") in self.account["execution"]["execution_universe"]}
                        if supported_config != set(self.account["execution"]["execution_universe"]):
                            self._metadata_errors.append("actual_demo_symbol_config_unavailable")
                        self._metadata_errors.extend(self._validate_execution_config(mode, actual_config))
                        self._record("actual_execution_config", "actual_execution_config",
                                     {"account_mode": mode, "symbol_config": actual_config,
                                      "paper_leverage": self.account["execution"].get("leverage")}, now=now)
                    except Exception as exc:
                        self._metadata_errors.append("actual_demo_execution_config_unavailable")
                        self._record("snapshot_error", "actual_execution_config",
                                     {"error_type": type(exc).__name__}, now=now)
                    self._metadata_checked_ms = now
                entry_snapshot_errors.extend(self._metadata_errors)
                try:
                    balance = self.adapter.fetch_balance()
                    self.store.append_account_snapshot({"balance": balance, "demo_policy_hash": self.policy_hash}, observed_ms=now)
                except Exception as exc:
                    balance = None
                    entry_snapshot_errors.append("balance_snapshot_unavailable")
                    self._record("snapshot_error", "balance_snapshot", {"error_type": type(exc).__name__}, now=now)
                if self.safety_runtime is not None:
                    self.safety_runtime.record_completions(self, now_ms=now)
                risk_state = self._observe_risk(balance, positions, now)
                self._apply_risk_actions(risk_state, now)
                open_orders_snapshot_available = True
                try:
                    open_orders = [order for order in self.adapter.fetch_open_orders()
                                   if _status(order["status"]) not in TERMINAL]
                except Exception as exc:
                    open_orders = []
                    open_orders_snapshot_available = False
                    entry_snapshot_errors.append("open_orders_snapshot_unavailable")
                    self._record("snapshot_error", "open_orders_snapshot", {"error_type": type(exc).__name__}, now=now)
                terminalized = self._finalize_absent_submissions(
                    now, positions, open_orders,
                    open_orders_snapshot_available=open_orders_snapshot_available)
                conflicts = self._ownership_conflicts(positions, open_orders)
                conflicts.extend(entry_snapshot_errors)
                self._status["ownership_conflicts"] = conflicts
                has_unknown = any(conflict == "unknown_submission"
                                  or conflict.startswith("unknown_submission:")
                                  for conflict in conflicts)
                self._status["alert"] = "blocked_unknown_exposure" if has_unknown else None
                blocked_pairs = sorted({conflict.partition(":")[2]
                                       for conflict in conflicts
                                       if conflict.startswith("unknown_submission:")
                                       and conflict.partition(":")[2]})
                self._status["blocked_pairs"] = blocked_pairs
                # Conflicting unrelated orders cannot suppress owned protection.
                if self.safety_runtime is not None:
                    self.safety_runtime.reconcile(self, now_ms=now, positions=positions)
                elif self.safety_runtime_required:
                    self._entries_enabled = False
                    self._status.update(entries_enabled=False, safety_runtime_reason="safety_runtime_unavailable")
                    try:
                        self._reconcile(now, cancel_entries=True)
                    except Exception as cancel_error:
                        self._status['safety_runtime_cancel_error'] = type(cancel_error).__name__
                        LOGGER.error('缺少安全运行时且入口撤销未完成：账户=%s 错误类型=%s；继续自有仓位保护',
                                     self.config.virtual_account_key, type(cancel_error).__name__)
                self._protect(now)
                checkpoint_ms = now
                for event in self.paper.events(self.config.strategy_id, self.last_sequence):
                    # Events can arrive during the preceding account requests.
                    # Assess each at processing time; explicit cycle clocks stay fixed.
                    event_now = _stamp(self.clock_ms()) if now_ms is None else now
                    self._paper_event(event, event_now, conflicts)
                    self.last_sequence = int(event["sequence_id"])
                    checkpoint_ms = max(checkpoint_ms, event_now)
                self._record("runner_checkpoint", "runner_checkpoint",
                             {"last_sequence_id": self.last_sequence, "entries_enabled": self._entries_enabled}, now=checkpoint_ms)
                net = self._net()
                orders = self._orders()
                terminalized = terminalized or any(
                    row.get("status") == ABSENT_LOOKUP_TERMINAL_STATUS for row in orders)
                scoped_only_unknown = bool(conflicts) and bool(blocked_pairs) and all(
                    conflict.startswith("unknown_submission:") for conflict in conflicts)
                next_status = ("blocked_unknown_exposure" if conflicts and not scoped_only_unknown else
                               "observing" if self._entries_enabled else
                               "paused_protecting" if net else "paused_flat")
                rejection_records = []
                list_comparisons = getattr(self.store, "list_comparisons", None)
                if callable(list_comparisons):
                    try:
                        rejection_records = list_comparisons(stage="submission_error", limit=1000)
                    except Exception:
                        rejection_records = []
                self._status.update(owned_positions={pair: str(qty) for pair, qty in net.items()},
                    last_sequence_id=self.last_sequence,
                    **attempted_entry_outcomes(orders, rejection_records),
                    status=next_status)
                self._status["submission_unknown_terminalized"] = terminalized
                if terminalized:
                    self._status["reconciliation_alert"] = "submission_unknown_terminalized"
                self._status["round_trips"] = derive_round_trips(self.store.runner_fills(), orders)
                self._status["trading_pnl_excludes_funding"] = True
                if self.account_coordinator is not None:
                    shared = self.account_coordinator.status()
                    self._status["shared_account_policy"] = shared["policy"]
                    self._status["shared_account"] = shared
                    self._status["blocked_pair_reasons"] = {
                        pair: "shared_pair_busy" for pair, owners in shared["pair_owners"].items()
                        if set(owners) - {self.config.virtual_account_key}}
            except Exception as exc:
                # Never send credential-bearing request/error text to status or logs.
                self._status.update(status="reconciliation_error", last_error=type(exc).__name__,
                                    risk_alert="critical_risk_protection_cycle_incomplete")
            finally:
                self._publish_status_snapshot()
            return self.status()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only preflight for one frozen Demo paper identity")
    parser.add_argument("--account", required=True)
    args = parser.parse_args(argv)
    from core.storage.data_store import DataStore
    store = DataStore().initialize()
    row = PaperEventSource(store).account(args.account)
    print(json.dumps({"strategy_id": row["strategy_id"], "rule_hash": row["rule_hash"],
                      "execution_hash": row["execution_hash"], "execution": row["execution"],
                      "environment": "binance_demo", "trading_enabled": False,
                      "credential_source": "frontend_encrypted_database"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
