"""agent-mobile-auto: AI-native cross-platform mobile automation engine."""

from agent_mobile_auto.protocol import (
    ActionResult,
    Envelope,
    ErrorInfo,
    MobileBackend,
    ObserveMode,
    Platform,
    SwipeDirection,
    TaskState,
)

__version__ = "0.2.0"

__all__ = [
    "ActionResult",
    "Envelope",
    "ErrorInfo",
    "MobileBackend",
    "ObserveMode",
    "Platform",
    "SwipeDirection",
    "TaskState",
    "__version__",
]
