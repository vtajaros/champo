"""Normalized error taxonomy for CHAMPO backend and AI providers."""

from __future__ import annotations

from enum import StrEnum

from champo.core.models import AssistantState


class ErrorCode(StrEnum):
    """Unified UPPER_SNAKE_CASE error codes defined by SOCKET_CONTRACT.md."""

    AUTH = "AUTH"
    RATE_LIMIT = "RATE_LIMIT"
    CONTEXT_LENGTH = "CONTEXT_LENGTH"
    BAD_REQUEST = "BAD_REQUEST"
    TOOL_SCHEMA = "TOOL_SCHEMA"
    NETWORK = "NETWORK"
    TIMEOUT = "TIMEOUT"
    INVALID_REQUEST = "INVALID_REQUEST"
    NOT_FOUND = "NOT_FOUND"
    BUSY = "BUSY"
    UNKNOWN = "UNKNOWN"


class ChampoError(Exception):
    """Base error carrying structured error code and recoverability."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        recoverable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.recoverable = recoverable


class ProviderError(ChampoError):
    """Normalized error originating from an AI provider adapter."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        provider: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        recoverable: bool = True,
    ) -> None:
        super().__init__(code=code, message=message, recoverable=recoverable)
        self.provider = provider
        self.retryable = retryable
        self.status_code = status_code


class InvalidStateTransitionError(ChampoError):
    """Raised when an invalid AssistantFSM transition is attempted."""

    def __init__(
        self,
        from_state: AssistantState,
        to_state: AssistantState,
    ) -> None:
        message = f"Invalid state transition: {from_state.value} -> {to_state.value}"
        super().__init__(code=ErrorCode.INVALID_REQUEST, message=message, recoverable=True)
        self.from_state = from_state
        self.to_state = to_state
