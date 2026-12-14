from decimal import Decimal

from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.config import load_config
from apps.supervisor.main import build_status
from packages.domain import Account, RiskInputs
from packages.execution import (
    FillEvidence,
    ObservationStatus,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    OrderWorkflow,
    apply_cancel_observation,
    apply_limit_observation,
    begin_limit,
    request_timeout_cancel,
)
from packages.risk import evaluate_risk


HEALTHY_CHECKS = RiskInputs(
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


def _intent() -> OrderIntent:
    return OrderIntent(
        client_order_id="integration-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1.00"),
        quantity_step=Decimal("0.01"),
        limit_price=Decimal("100"),
        created_at_ms=1_000,
        timeout_at_ms=2_000,
    )


def _observation(status: ObservationStatus, *, at: int, quantity: str = "0", reason: str | None = None):
    quantity_decimal = Decimal(quantity)
    fills = ()
    average_price = None
    if quantity_decimal:
        average_price = Decimal("100")
        fills = (
            FillEvidence(
                fill_id=f"fill-{at}",
                quantity=quantity_decimal,
                expected_price=Decimal("100"),
                actual_price=Decimal("100"),
                fee=Decimal("0.01"),
                funding_fee=Decimal("0"),
                realized_pnl=Decimal("0"),
                occurred_at_ms=at,
            ),
        )
    return OrderObservation(
        status=status,
        observed_at_ms=at,
        executed_quantity=quantity_decimal,
        average_price=average_price,
        venue_order_id="venue-1",
        reason=reason,
        fills=fills,
    )


def test_api_readiness_is_explicit_when_market_data_is_unavailable():
    def unavailable_provider(name: str):
        if name == "health":
            return {
                "source": "binance_usdm_public",
                "status": "unavailable",
                "connected": False,
                "provider_configured": True,
                "market_data": {"code": "region_unavailable"},
            }
        return {"source": "binance_usdm_public", "items": []}

    client = TestClient(create_app(unavailable_provider))
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "unavailable"
    assert health.json()["connected"] is False
    assert client.get("/api/v1/signals").json()["items"] == []


def test_default_configuration_fails_closed_for_paper_and_demo(tmp_path):
    config_file = tmp_path / "runtime.toml"
    config_file.write_text(
        """
[paper]
enabled = true
[demo]
enabled = true
account_read_enabled = true
[reconciliation]
enabled = true
""".strip(),
        encoding="utf-8",
    )
    status = build_status(load_config(config_file))
    assert status["status"] == "blocked"
    assert status["can_trade"] is False
    assert status["services"]["paper"]["state"] == "blocked"
    assert status["services"]["demo"]["state"] == "read_only_account_reader"
    assert status["services"]["reconciliation"]["state"] == "blocked"
    assert set(status["blockers"]) == {
        "paper_engine_not_composed",
        "demo_execution_not_composed",
        "account_reconciliation_not_composed",
    }


def test_risk_gate_turns_stale_market_state_into_reduce_only():
    account = Account(
        account_id="integration",
        equity=Decimal("1000"),
        day_start_equity=Decimal("1000"),
        peak_equity=Decimal("1000"),
        currency="USDT",
        margin_mode="isolated",
    )
    decision = evaluate_risk(account, HEALTHY_CHECKS.model_copy(update={"data_fresh": False}))
    assert decision.mode == "reduce_only"
    assert decision.allow_increase is False
    assert decision.cancel_opening_orders is True
    assert decision.maintain_protection is True
    assert decision.reasons == ("data_stale",)


def test_unknown_cancel_is_quarantined_without_market_retry():
    started = begin_limit(OrderWorkflow(_intent()), execution_enabled=True, allow_increase=True)
    opened = apply_limit_observation(
        started.workflow,
        _observation(ObservationStatus.OPEN, at=1_100),
    )
    cancelled = request_timeout_cancel(opened.workflow, now_ms=2_000)
    quarantined = apply_cancel_observation(
        cancelled.workflow,
        _observation(ObservationStatus.UNKNOWN, at=2_100, reason="venue_timeout"),
    )
    assert quarantined.workflow.status is OrderStatus.QUARANTINED
    assert quarantined.command is None
    assert quarantined.workflow.quarantine_reason == "venue_timeout"


def test_timeout_cancel_with_confirmed_cancel_emits_single_fallback():
    started = begin_limit(OrderWorkflow(_intent()), execution_enabled=True, allow_increase=True)
    opened = apply_limit_observation(
        started.workflow,
        _observation(ObservationStatus.OPEN, at=1_100),
    )
    cancelled = request_timeout_cancel(opened.workflow, now_ms=2_000)
    fallback = apply_cancel_observation(
        cancelled.workflow,
        _observation(ObservationStatus.CANCELLED, at=2_100),
    )
    assert fallback.workflow.status is OrderStatus.FALLBACK_SUBMITTING
    assert fallback.command is not None
    assert fallback.command.intent.quantity == Decimal("0.25")
