"""In-memory execution orchestration with no venue transport by default."""

from .service import ExecutionService, ServiceResult

__all__ = ["ExecutionService", "ServiceResult"]
