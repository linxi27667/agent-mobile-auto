"""Unified cross-platform mobile automation protocol, refs, and JSON envelope."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from agent_mobile_auto.errors import ErrorCode, InvalidArgsError, MobileAutoError

SCHEMA_VERSION = "1.0"

Platform = Literal["android", "ios"]
CapabilityStatus = Literal["verified", "unsupported", "not-tested", "blocked", "failed"]
TaskState = Literal[
    "QUEUED",
    "RUNNING",
    "VERIFYING",
    "SUCCESS",
    "FAILED",
    "BLOCKED",
    "NEEDS_REVIEW",
    "CANCELLED",
]
SwipeDirection = Literal["up", "down", "left", "right"]
ObserveMode = Literal["compact", "diff", "full"]


def parse_scoped_ref(raw_ref: str, explicit_snapshot_id: str | None = None) -> tuple[str, str]:
    """Parse ``@snap-1-0001:e03`` or ``e03`` + ``explicit_snapshot_id``.

    Scoped refs (aligned with agent-desktop ``@snapshot:ref``) bind every tap/long-press
    to the exact snapshot from which the element was observed. Bare refs without a
    snapshot_id are rejected fail-closed.
    """
    token = raw_ref.strip()
    if not token:
        raise InvalidArgsError("Element ref must be non-empty")

    if token.startswith("@"):
        token = token[1:]

    if ":" in token:
        snap_part, ref_part = token.rsplit(":", 1)
        snap_part = snap_part.strip()
        ref_part = ref_part.strip()
        if not snap_part or not ref_part:
            raise InvalidArgsError(
                f"Malformed scoped ref {raw_ref!r}; expected '@<snapshot_id>:<ref>' (e.g. '@snap-1-0001:e01')"
            )
        if explicit_snapshot_id and explicit_snapshot_id.strip() != snap_part:
            raise InvalidArgsError(
                f"Scoped ref snapshot {snap_part!r} conflicts with --snapshot-id {explicit_snapshot_id!r}"
            )
        return snap_part, ref_part

    if explicit_snapshot_id and explicit_snapshot_id.strip():
        return explicit_snapshot_id.strip(), token

    raise InvalidArgsError(
        f"Bare ref {raw_ref!r} rejected; pass a scoped ref '@<snapshot_id>:{token}' or --snapshot-id"
    )


def format_scoped_ref(snapshot_id: str, ref: str) -> str:
    return f"@{snapshot_id}:{ref}"


@dataclass(slots=True)
class ActionResult:
    """Structured outcome for a unified device action."""

    ok: bool
    state: TaskState
    action: str
    ms: float
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ErrorInfo:
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Envelope:
    """Canonical JSON response envelope shared by CLI and MCP tools."""

    ok: bool
    command: str
    data: dict[str, Any] | None = None
    error: ErrorInfo | None = None
    version: str = SCHEMA_VERSION

    @classmethod
    def success(cls, command: str, data: dict[str, Any]) -> Envelope:
        return cls(ok=True, command=command, data=data, error=None)

    @classmethod
    def failure(
        cls,
        command: str,
        exc: BaseException,
        *,
        code: ErrorCode | str | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> Envelope:
        if isinstance(exc, MobileAutoError):
            eff_code = str(code or exc.code)
            eff_retry = exc.retryable if retryable is None else retryable
            eff_details = {**exc.details, **(details or {})}
        else:
            eff_code = str(code or ErrorCode.BACKEND_ERROR)
            eff_retry = bool(retryable) if retryable is not None else False
            eff_details = details or {}
        return cls(
            ok=False,
            command=command,
            data=None,
            error=ErrorInfo(
                code=eff_code,
                message=str(exc),
                retryable=eff_retry,
                details=eff_details,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": self.version,
            "ok": self.ok,
            "command": self.command,
        }
        if self.data is not None:
            out["data"] = self.data
        if self.error is not None:
            out["error"] = asdict(self.error)
        return out


@runtime_checkable
class MobileBackend(Protocol):
    """Minimal cross-platform mobile control interface (Android & iOS).

    Contract:
    - Unsupported actions MUST raise ``UnsupportedActionError`` rather than silently no-op.
    - Ambiguous post-dispatch timeouts MUST return ``state="NEEDS_REVIEW"``; callers must
      re-observe rather than blindly replaying mutations.
    - Device identity MUST be explicit (never silently fall back to first connected device).
    """

    platform: str
    device_id: str

    def connect(self) -> None: ...

    def health_check(self) -> dict[str, Any]: ...

    def get_capabilities(self) -> dict[str, Any]: ...

    def observe(self, mode: ObserveMode = "compact") -> tuple[Any, str]: ...

    def screenshot(self) -> bytes: ...

    def tap(self, ref: str, snapshot_id: str) -> ActionResult: ...

    def long_press(self, ref: str, snapshot_id: str, duration_ms: int = 800) -> ActionResult: ...

    def tap_xy(self, x: int, y: int, snapshot_id: str) -> ActionResult: ...

    def swipe(
        self,
        direction: SwipeDirection,
        distance: float = 0.5,
        duration_ms: int = 300,
    ) -> ActionResult: ...

    def type_text(self, text: str, clear: bool = False) -> ActionResult: ...

    def press_key(self, key: str) -> ActionResult: ...

    def launch_app(self, app_id: str) -> ActionResult: ...

    def stop_app(self, app_id: str) -> ActionResult: ...

    def list_apps(self) -> list[dict[str, Any]]: ...

    def get_foreground_app(self) -> str: ...

    def home(self) -> ActionResult: ...

    def back(self) -> ActionResult: ...

    def close(self) -> None: ...
