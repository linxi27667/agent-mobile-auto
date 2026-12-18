"""Structured exception hierarchy and retryability metadata."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """Machine-readable error codes for CLI JSON envelopes and MCP responses."""

    INVALID_ARGS = "INVALID_ARGS"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    UNSUPPORTED_ACTION = "UNSUPPORTED_ACTION"
    STALE_REF = "STALE_REF"
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    ELEMENT_NOT_FOUND = "ELEMENT_NOT_FOUND"
    LEASE_BUSY = "LEASE_BUSY"
    MANUAL_TAKEOVER = "MANUAL_TAKEOVER"
    PORT_OWNERSHIP_CONFLICT = "PORT_OWNERSHIP_CONFLICT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    ASSERTION_FAILED = "ASSERTION_FAILED"
    TIMEOUT = "TIMEOUT"
    BACKEND_ERROR = "BACKEND_ERROR"


class MobileAutoError(RuntimeError):
    """Base structured error with machine-readable code and retry disposition."""

    code: ErrorCode = ErrorCode.BACKEND_ERROR
    retryable: bool = False
    exit_code: int = 1

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = retryable
        self.details: dict[str, Any] = details or {}


class InvalidArgsError(MobileAutoError):
    code = ErrorCode.INVALID_ARGS
    retryable = False


class UnsupportedActionError(MobileAutoError):
    """Raised when a platform backend explicitly does not support an action."""

    code = ErrorCode.UNSUPPORTED_ACTION
    retryable = False


class StaleSnapshotError(MobileAutoError):
    """Raised when an action references an outdated snapshot or changed live UI."""

    code = ErrorCode.STALE_SNAPSHOT
    retryable = True


class ElementNotFoundError(MobileAutoError):
    """Raised when a target ref or semantic locator cannot be resolved."""

    code = ErrorCode.ELEMENT_NOT_FOUND
    retryable = True


class LeaseError(MobileAutoError):
    """Raised when exclusive device lease acquisition or validation fails."""

    code = ErrorCode.LEASE_BUSY
    retryable = True
    exit_code = 2


class ManualTakeoverError(LeaseError):
    """Raised when automated writes are blocked by a human manual takeover lock."""

    code = ErrorCode.MANUAL_TAKEOVER
    retryable = False
    exit_code = 2


class PortOwnershipError(MobileAutoError):
    """Raised when a loopback WDA port is unverified or bound to another UDID."""

    code = ErrorCode.PORT_OWNERSHIP_CONFLICT
    retryable = False


class UncertainActionError(MobileAutoError):
    """Raised when a mutating request outcome is ambiguous (caller must re-observe)."""

    code = ErrorCode.NEEDS_REVIEW
    retryable = False


class WaitTimeoutError(MobileAutoError):
    """Raised when a wait condition does not match before deadline."""

    code = ErrorCode.TIMEOUT
    retryable = True


class AssertionFailedError(MobileAutoError):
    """Raised when a deterministic UI assertion checkpoint fails."""

    code = ErrorCode.ASSERTION_FAILED
    retryable = False
