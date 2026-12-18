"""agent-mobile-auto: AI-native cross-platform mobile automation engine."""

from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions
from agent_mobile_auto.logcat_audit import audit_logcat, audit_logcat_file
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
from agent_mobile_auto.recorder import (
    compile_trace_to_pipeline,
    compile_trace_to_python,
    export_workflow,
)

__version__ = "0.4.0"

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
    "audit_logcat",
    "audit_logcat_file",
    "compile_trace_to_pipeline",
    "compile_trace_to_python",
    "diff_snapshots",
    "evaluate_ui_assertions",
    "export_workflow",
]
