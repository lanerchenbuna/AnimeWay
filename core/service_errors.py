"""Stable service failures shared by dialogue, AI and business tools."""
from __future__ import annotations

from enum import Enum
import sqlite3


class ErrorCode(str, Enum):
    INVALID_INPUT = "invalid_input"
    IDENTITY_REQUIRED = "identity_required"
    NOT_FOUND = "not_found"
    VERSION_CONFLICT = "version_conflict"
    ACTION_NOT_AUTHORIZED = "action_not_authorized"
    QUOTA_EXCEEDED = "quota_exceeded"
    SERVICE_DISABLED = "service_disabled"
    STORAGE_UNAVAILABLE = "storage_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_RESPONSE_INVALID = "provider_response_invalid"
    UNKNOWN_TOOL = "unknown_tool"
    TASK_BUSY = "task_busy"
    TASK_SUPERSEDED = "task_superseded"
    BUDGET_EXCEEDED = "budget_exceeded"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    PROPOSAL_STALE = "proposal_stale"


class ServiceError(ValueError):
    """ValueError compatibility keeps existing UI error handling working."""

    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable

    def payload(self) -> dict:
        return {"code": self.code.value, "message": str(self), "retryable": self.retryable}


def service_error(exc: Exception) -> ServiceError:
    if isinstance(exc, ServiceError):
        return exc
    if isinstance(exc, (OSError, sqlite3.Error)):
        return ServiceError(ErrorCode.STORAGE_UNAVAILABLE, "数据暂不可用，请稍后重新读取", retryable=True)
    return ServiceError(ErrorCode.INVALID_INPUT, str(exc))
