"""agent-mobile-auto: AI-native cross-platform mobile automation engine."""

from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions
from agent_mobile_auto.files import adb_files_ls, adb_files_pull, adb_files_push, adb_files_rm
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
from agent_mobile_auto.telephony import (
    dial_number,
    get_call_state,
    hangup_call,
    parse_telephony_registry,
    send_dtmf,
)

__version__ = "0.5.0"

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
    "adb_files_ls",
    "adb_files_pull",
    "adb_files_push",
    "adb_files_rm",
    "audit_logcat",
    "audit_logcat_file",
    "compile_trace_to_pipeline",
    "compile_trace_to_python",
    "dial_number",
    "diff_snapshots",
    "evaluate_ui_assertions",
    "export_workflow",
    "get_call_state",
    "hangup_call",
    "parse_telephony_registry",
    "send_dtmf",
]
