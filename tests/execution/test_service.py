from decimal import Decimal

from apps.execution import ExecutionService
from packages.execution import OrderIntent, OrderStatus


def make_intent(reduce_only=False):
    return OrderIntent(
        client_order_id="service-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("1"),
        quantity_step=Decimal("0.01"),
        limit_price=Decimal("100"),
        created_at_ms=1,
        timeout_at_ms=2,
        reduce_only=reduce_only,
    )


def test_service_defaults_to_blocked_and_keeps_workflow_audit():
    service = ExecutionService()
    result = service.start(make_intent())
    assert result.transition.workflow.status is OrderStatus.BLOCKED
    assert result.dispatch is None
    assert service.blocked()
    assert not service.has_open_work()


def test_service_rejects_duplicate_intents():
    service = ExecutionService()
    service.start(make_intent())
    try:
        service.start(make_intent())
    except ValueError as error:
        assert "duplicate" in str(error)
    else:
        raise AssertionError("duplicate intent was accepted")
