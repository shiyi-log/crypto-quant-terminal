"""Fail-closed order workflow contracts.

This package creates order commands and consumes externally supplied evidence.
It contains no exchange client, network transport, or automatic submission path.
"""

from .workflow import (
    CancelOrder,
    DispatchResult,
    ExecutionPort,
    FillEvidence,
    FallbackIntent,
    NoopExecutionPort,
    ObservationStatus,
    OrderIntent,
    OrderObservation,
    OrderStatus,
    OrderWorkflow,
    SubmitLimit,
    SubmitMarket,
    Transition,
    ExecutionValidationError,
    InvalidTransitionError,
    apply_cancel_observation,
    apply_limit_observation,
    apply_market_observation,
    begin_limit,
    request_timeout_cancel,
)
from .binance_demo import (
    BinanceDemoExecutionPort,
    DEMO_BASE_URL,
    DemoTransport,
    DemoTransportError,
    ProtectionOrder,
    UrllibDemoTransport,
)

__all__ = [
    "CancelOrder",
    "DispatchResult",
    "ExecutionPort",
    "FillEvidence",
    "FallbackIntent",
    "NoopExecutionPort",
    "ObservationStatus",
    "OrderIntent",
    "OrderObservation",
    "OrderStatus",
    "OrderWorkflow",
    "SubmitLimit",
    "SubmitMarket",
    "Transition",
    "ExecutionValidationError",
    "InvalidTransitionError",
    "apply_cancel_observation",
    "apply_limit_observation",
    "apply_market_observation",
    "begin_limit",
    "request_timeout_cancel",
    "BinanceDemoExecutionPort",
    "DEMO_BASE_URL",
    "DemoTransport",
    "DemoTransportError",
    "ProtectionOrder",
    "UrllibDemoTransport",
]
