"""Zero-dependency Model Context Protocol (MCP) server over stdio (JSON-RPC 2.0)."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from agent_mobile_auto import __version__
from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions, load_snapshot
from agent_mobile_auto.daemon import SessionPool
from agent_mobile_auto.engine import (
    batch_requires_write,
    execute_batch,
    list_all_devices,
    make_adapter,
    save_tracker,
)
from agent_mobile_auto.errors import (
    ErrorCode,
    InvalidArgsError,
    LeaseError,
    MobileAutoError,
    UnsupportedActionError,
)
from agent_mobile_auto.files import adb_files_ls, adb_files_pull, adb_files_push, adb_files_rm
from agent_mobile_auto.guards import (
    ScreenLine,
    TargetSpec,
    is_share_ui_visible,
    select_collision_free_short_query,
    title_matches_target,
    verify_search_box_echo,
    verify_short_query_echo,
)
from agent_mobile_auto.learnings import (
    AppLearning,
    list_app_learnings,
    load_app_learning,
    save_app_learning,
)
from agent_mobile_auto.lease import (
    DeviceLease,
    clear_manual_mode,
    ensure_write_allowed,
    recover_device,
    set_manual_mode,
)
from agent_mobile_auto.locators import is_semantic_locator
from agent_mobile_auto.logcat_audit import audit_logcat, audit_logcat_file
from agent_mobile_auto.protocol import Envelope, parse_scoped_ref
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.som import compress_screenshot
from agent_mobile_auto.telephony import dial_number, get_call_state, hangup_call, send_dtmf
from agent_mobile_auto.trace import compile_trace_report
from agent_mobile_auto.uitree_audit import (
    PRE_TAP_MAX_SHIFT_PX,
    compile_uitree_audit_report,
    diff_android_uitree,
    lint_automation_playbook,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

_DEVICE_PROPS: dict[str, Any] = {
    "platform": {"type": "string", "enum": ["android", "ios"], "description": "Target mobile OS"},
    "device": {"type": "string", "description": "Explicit Android ADB serial or iOS UDID"},
    "driver": {
        "type": "string",
        "enum": ["u2", "adb"],
        "description": "Android backend driver (default: u2)",
    },
    "wda_port": {"type": "integer", "description": "Loopback iOS WDA port (default: 8100)"},
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mobile_devices",
        "description": "List connected Android (ADB) and iOS (pymobiledevice3) physical devices.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mobile_doctor",
        "description": "Check device health, supported capabilities, iOS signing expiry, and exclusive lease status.",
        "inputSchema": {
            "type": "object",
            "properties": {**_DEVICE_PROPS},
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_observe",
        "description": "Capture compact L1 UI tree, L2 semantic diff, or full XML snapshot with scoped refs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "mode": {"type": "string", "enum": ["compact", "diff", "full"], "default": "compact"},
                "interactive_only": {"type": "boolean", "default": False},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_find",
        "description": "Search UI elements by semantic locator (e.g. role:Button[name='OK']), text, role, or resource_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "locator": {"type": "string", "description": "Optional semantic locator e.g. role:Button[name~='Wi-Fi']"},
                "text": {"type": "string"},
                "exact": {"type": "boolean", "default": False},
                "role": {"type": "string"},
                "resource_id": {"type": "string"},
                "interactive_only": {"type": "boolean", "default": False},
                "refresh": {"type": "boolean", "default": True},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_wait",
        "description": "Poll UI until a matching element or foreground app appears (or disappears when gone=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "text": {"type": "string"},
                "exact": {"type": "boolean", "default": False},
                "role": {"type": "string"},
                "resource_id": {"type": "string"},
                "app": {"type": "string"},
                "gone": {"type": "boolean", "default": False},
                "timeout_s": {"type": "number", "default": 10.0},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_screenshot",
        "description": "Capture raw or Set-of-Mark (SoM) annotated screenshot and return image content directly to VLM (recommend max_width=900, format='WEBP' for speed/tokens).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "som": {
                    "type": "boolean",
                    "default": False,
                    "description": "Overlay numbered [eXX] Set-of-Mark bounding boxes",
                },
                "interactive_only": {"type": "boolean", "default": True},
                "max_width": {"type": "integer", "description": "Optional resize width (e.g. 720 or 900) to save vision tokens"},
                "format": {"type": "string", "enum": ["PNG", "JPEG", "WEBP"], "default": "PNG"},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_tap",
        "description": "Tap a semantic locator, scoped ref ('@snap-1-0001:e03'), normalized (rx, ry), or pixel (x, y) coordinate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "locator": {"type": "string", "description": "Semantic locator e.g. role:Button[name='OK'] or id:main"},
                "ref": {"type": "string", "description": "Scoped ref '@<snapshot_id>:e01' or ref + snapshot_id"},
                "snapshot_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "rx": {"type": "number", "description": "Normalized X coordinate in [0.0, 1.0]"},
                "ry": {"type": "number", "description": "Normalized Y coordinate in [0.0, 1.0]"},
                "verify_frame_change": {"type": "boolean", "default": False},
                "verify_before_tap": {"type": "boolean"},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_long_press",
        "description": "Long-press a scoped element ref bound to snapshot_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "ref": {"type": "string"},
                "snapshot_id": {"type": "string"},
                "duration_ms": {"type": "integer", "default": 800},
            },
            "required": ["platform", "device", "ref"],
        },
    },
    {
        "name": "mobile_swipe",
        "description": "Swipe screen in direction up/down/left/right or between pixel coordinates (x1,y1)->(x2,y2).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "distance": {"type": "number", "default": 0.5},
                "duration_ms": {"type": "integer", "default": 300},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_type",
        "description": "Type Unicode/CJK text into the focused input field (preserves Android IME).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "text": {"type": "string"},
                "clear": {"type": "boolean", "default": False},
            },
            "required": ["platform", "device", "text"],
        },
    },
    {
        "name": "mobile_press_key",
        "description": "Press a device key (home, back, enter, delete, volume_up, volume_down).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "key": {"type": "string"},
            },
            "required": ["platform", "device", "key"],
        },
    },
    {
        "name": "mobile_app",
        "description": "Launch, stop, or list installed applications on the target device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "action": {"type": "string", "enum": ["launch", "stop", "list"]},
                "app": {"type": "string", "description": "Android package or iOS bundle ID (required for launch/stop)"},
            },
            "required": ["platform", "device", "action"],
        },
    },
    {
        "name": "mobile_lease",
        "description": "Inspect device lease status, set/release manual human takeover lock, or run isolated device recovery.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "enum": ["android", "ios"]},
                "device": {"type": "string"},
                "action": {"type": "string", "enum": ["status", "manual", "release", "recover"], "default": "status"},
                "owner": {"type": "string", "default": "human"},
                "task": {"type": "string", "default": "manual-takeover"},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_batch",
        "description": "Execute a multi-step action sequence in one live session and lease. Set receipt=true for compact status and timing only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Ordered list of step objects, each with an 'action' key",
                },
                "stop_on_error": {"type": "boolean", "default": True},
                "receipt": {"type": "boolean", "default": False},
                "attempt_id": {"type": "string", "description": "Optional 6-64 char attempt ID echoed back in receipts"},
            },
            "required": ["platform", "device", "steps"],
        },
    },
    {
        "name": "mobile_exec",
        "description": "Code-First runner: execute a conditional Python workflow snippet with injected 'mobile' facade in a single session & lease.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "code": {"type": "string", "description": "Python workflow snippet using 'mobile' facade; assign 'result' to return data"},
            },
            "required": ["platform", "device", "code"],
        },
    },
    {
        "name": "mobile_open_url",
        "description": "Open a Deep-Link URI (https://..., weixin://...) or Android intent action directly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "url": {"type": "string"},
                "app": {"type": "string", "description": "Optional target Android package"},
            },
            "required": ["platform", "device", "url"],
        },
    },
    {
        "name": "mobile_learnings",
        "description": "List, read, or save structured per-app operational learnings (accessibility quirks, locators, relative regions).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "show", "save"], "default": "list"},
                "app_id": {"type": "string"},
                "profile": {"type": "object", "description": "AppLearning JSON object (for action='save')"},
            },
        },
    },
    {
        "name": "mobile_diff_snapshots",
        "description": "Compute deterministic element-level diff (added, removed, modified) between two UI snapshots or live device states.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "before": {
                    "type": ["object", "string"],
                    "description": "Before snapshot object, tracker state, XML string, or local file path",
                },
                "after": {
                    "type": ["object", "string"],
                    "description": "After snapshot object, tracker state, XML string, or local file path (omit to diff against live device observe)",
                },
                **_DEVICE_PROPS,
            },
        },
    },
    {
        "name": "mobile_assert_ui",
        "description": "Evaluate deterministic UI assertions (text_exists, text_absent, id_exists, role_count_gte, bounds_within, package_equals) against a snapshot or live device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "snapshot": {
                    "type": ["object", "string"],
                    "description": "Optional snapshot object, XML string, or local file path (omit to capture live snapshot)",
                },
                "assertions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of assertion objects with 'type' in {text_exists, text_absent, id_exists, role_count_gte, bounds_within, package_equals}",
                },
                "refresh": {"type": "boolean", "default": True},
            },
            "required": ["assertions"],
        },
    },
    {
        "name": "mobile_audit_logcat",
        "description": "Audit Android logcat text (threadtime/brief/raw) or live device logcat for FATAL EXCEPTION, ANR, native SIGSEGV/SIGABRT crashes, OutOfMemoryError, and StrictMode violations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "log_text": {"type": "string", "description": "Raw Android logcat text dump to audit offline"},
                "path": {"type": "string", "description": "Optional local file path to an Android logcat dump"},
                "package": {"type": "string", "description": "Optional Android package name filter"},
                "lines": {"type": "integer", "default": 1000, "description": "Tail lines when capturing live logcat"},
                "clear": {"type": "boolean", "default": False, "description": "Clear logcat buffer after live capture"},
                "allow_strict_mode": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mobile_files",
        "description": "Explicitly targeted Android ADB file primitives (push, pull, ls, rm). push/rm acquire DeviceLease; rm requires yes=true and rejects protected paths/directories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["push", "pull", "ls", "rm"]},
                "device": {"type": "string", "description": "Explicit Android ADB serial"},
                "local_path": {"type": "string"},
                "remote_path": {"type": "string"},
                "remote_dir": {"type": "string"},
                "media_scan": {"type": "boolean", "default": False},
                "yes": {"type": "boolean", "default": False},
            },
            "required": ["action", "device"],
        },
    },
    {
        "name": "mobile_call",
        "description": "Android telephony control (state, dial, hangup, dtmf) with explicit ADB serial and DeviceLease on mutating actions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["state", "dial", "hangup", "dtmf"]},
                "device": {"type": "string", "description": "Explicit Android ADB serial"},
                "number": {"type": "string", "description": "Destination phone number (for action='dial')"},
                "digit": {"type": "string", "description": "DTMF digit 0-9, *, # (for action='dtmf')"},
            },
            "required": ["action", "device"],
        },
    },
    {
        "name": "mobile_guard",
        "description": "Generic reliability guardrails (v0.6): collision-free short search query selection, search-box echo verification, screen title match check, and positive-proof share-sheet exit verification.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["short_query", "verify_title", "verify_echo", "verify_share_exit"],
                },
                "name": {"type": "string"},
                "is_group": {"type": "boolean", "default": False},
                "rivals": {"type": "array", "items": {"type": "string"}},
                "rivals_complete": {"type": "boolean", "default": False},
                "query": {"type": "string"},
                "short": {"type": "boolean", "default": False},
                "lines": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Recognized OCR lines [{text, score, x, y}]",
                },
                "target_app": {"type": "string"},
                "home_package": {"type": "string"},
                "foreground_package": {"type": "string"},
                "foreground_activity": {"type": "string"},
                "outside_activities": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
        },
    },
    {
        "name": "mobile_wait_stable",
        "description": "Wait deterministically until consecutive UI snapshots (and optional perceptual frame dHash) settle within a debounce window, with optional UI condition matching and Android Logcat crash/ANR abort triggers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_PROPS,
                "stable_ms": {"type": "number", "default": 600.0},
                "min_stable_samples": {"type": "integer", "default": 2},
                "timeout_s": {"type": "number", "default": 10.0},
                "interval_s": {"type": "number", "default": 0.25},
                "check_frame": {"type": "boolean", "default": False},
                "frame_threshold": {"type": "integer", "default": 2},
                "ignore_bounds_jitter_px": {"type": "integer", "default": 0},
                "app": {"type": "string"},
                "text": {"type": "string"},
                "exact": {"type": "boolean", "default": False},
                "role": {"type": "string"},
                "resource_id": {"type": "string"},
                "gone": {"type": "boolean", "default": False},
                "assertions": {"type": "array", "items": {"type": "object"}},
                "abort_on_crash": {"type": "boolean", "default": False},
                "crash_package": {"type": "string"},
            },
            "required": ["platform", "device"],
        },
    },
    {
        "name": "mobile_trace_report",
        "description": "Compile a PhaseJournal JSONL or structured action trace (+ optional screenshots) into a zero-CDN single-file interactive HTML timeline & audit report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trace_path": {"type": "string", "description": "Local path to trace or PhaseJournal JSONL/JSON file"},
                "trace": {"type": ["array", "object", "string"], "description": "Optional inline trace array/object/JSONL string"},
                "journal_path": {"type": "string", "description": "Optional companion PhaseJournal JSONL file"},
                "screenshots_dir": {"type": "string"},
                "out_path": {"type": "string", "description": "Output HTML file path"},
                "title": {"type": "string"},
                "embed_screenshots": {"type": "boolean", "default": True},
                "max_screenshot_width": {"type": "integer", "default": 720},
                "write_file": {"type": "boolean", "default": True},
                "include_html": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mobile_uitree_diff",
        "description": "Offline Android uiautomator XML hierarchy diff outputting added/removed/modified control trees, resource-id/content-desc/bounds drift inventory, drift_score, and optional zero-CDN HTML audit card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "before_xml": {
                    "type": "string",
                    "description": "Baseline Android uiautomator XML string or local file path",
                },
                "after_xml": {
                    "type": "string",
                    "description": "Updated Android uiautomator XML string or local file path",
                },
                "bounds_shift_threshold_px": {"type": "number", "default": 24.0},
                "out_json_path": {"type": "string", "description": "Optional JSON audit report output path"},
                "out_html_path": {"type": "string", "description": "Optional zero-CDN HTML audit card output path"},
                "title": {"type": "string"},
                "include_html": {"type": "boolean", "default": False},
            },
            "required": ["before_xml", "after_xml"],
        },
    },
    {
        "name": "mobile_lint_playbook",
        "description": "Static selector & safety linter for mobile automation playbooks (flags raw coordinate taps, unanchored fragile indices, missing timeout/fallback, high-risk submit/payment nodes without human confirmation gates, and drifted selectors) with JSON + optional zero-CDN HTML audit card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "playbook": {
                    "type": ["array", "object", "string"],
                    "description": "Automation playbook steps array, object {steps:[...]}, JSON string, or local file path",
                },
                "before_xml": {"type": "string", "description": "Optional baseline Android XML for selector drift cross-check"},
                "after_xml": {"type": "string", "description": "Optional updated Android XML for selector drift cross-check"},
                "strict": {"type": "boolean", "default": False},
                "out_json_path": {"type": "string", "description": "Optional JSON audit report output path"},
                "out_html_path": {"type": "string", "description": "Optional zero-CDN HTML audit card output path"},
                "title": {"type": "string"},
                "include_html": {"type": "boolean", "default": False},
            },
            "required": ["playbook"],
        },
    },
]


class MobileMcpServer:
    """JSON-RPC 2.0 MCP server with warm in-process SessionPool for low-latency tool calls."""

    def __init__(
        self,
        *,
        lock_dir: Path | str | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self.lock_dir = lock_dir
        self.state_dir = state_dir
        self.pool = SessionPool(
            lock_dir=lock_dir,
            state_dir=state_dir,
            adapter_factory=lambda *a, **kw: make_adapter(*a, **kw),
        )

    def _adapter_and_state(self, args: dict[str, Any]) -> tuple[Any, Path]:
        if not args.get("platform") or not args.get("device"):
            raise InvalidArgsError("Tool requires explicit 'platform' and 'device'")
        platform = str(args["platform"]).strip().lower()
        device = str(args["device"]).strip()
        return self.pool.get(
            platform,
            device,
            driver=str(args.get("driver", "u2")),
            wda_port=int(args.get("wda_port", 8100)),
        )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}
        try:
            content = self._dispatch_tool(name, args)
            return {"content": content, "isError": False}
        except Exception as exc:
            env = Envelope.failure(name, exc)
            return {
                "content": [{"type": "text", "text": json.dumps(env.to_dict(), ensure_ascii=False, indent=2)}],
                "isError": True,
            }

    def _text_block(self, env: Envelope) -> list[dict[str, Any]]:
        return [{"type": "text", "text": json.dumps(env.to_dict(), ensure_ascii=False, indent=2)}]

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        if name == "mobile_devices":
            return self._text_block(Envelope.success(name, list_all_devices()))

        if name == "mobile_learnings":
            act = str(args.get("action", "list")).lower()
            if act == "list":
                items = list_app_learnings()
                return self._text_block(Envelope.success(name, {"count": len(items), "items": [i.to_dict() for i in items]}))
            if act == "show":
                app_id = str(args.get("app_id") or "").strip()
                item = load_app_learning(app_id)
                if item is None:
                    raise InvalidArgsError(f"No learning profile found for {app_id!r}")
                return self._text_block(Envelope.success(name, item.to_dict()))
            if act == "save":
                prof = args.get("profile")
                if not isinstance(prof, dict) or not prof.get("app_id"):
                    raise InvalidArgsError("mobile_learnings save requires 'profile' object with 'app_id'")
                saved = save_app_learning(AppLearning.from_dict(prof))
                return self._text_block(Envelope.success(name, {"path": str(saved), "app_id": prof["app_id"]}))
            raise InvalidArgsError(f"Unsupported mobile_learnings action {act!r}")

        if name == "mobile_lease":
            plat = str(args["platform"])
            dev = str(args["device"])
            act = str(args.get("action", "status")).lower()
            if act == "manual":
                meta = set_manual_mode(
                    plat, dev, owner=str(args.get("owner", "human")), task=str(args.get("task", "manual-takeover")), lock_dir=self.lock_dir
                )
                return self._text_block(Envelope.success(name, {"mode": "manual", "lease": meta}))
            if act == "release":
                res = clear_manual_mode(plat, dev, lock_dir=self.lock_dir)
                return self._text_block(Envelope.success(name, res))
            if act == "recover":
                self.pool.drop(plat, dev)
                res = recover_device(plat, dev, lock_dir=self.lock_dir)
                return self._text_block(Envelope.success(name, res))
            st = DeviceLease(plat, dev, lock_dir=self.lock_dir).status()
            return self._text_block(Envelope.success(name, st))

        if name == "mobile_diff_snapshots":
            raw_before = args.get("before")
            raw_after = args.get("after")
            if raw_before is not None and raw_after is not None:
                res = diff_snapshots(load_snapshot(raw_before), load_snapshot(raw_after))
                return self._text_block(Envelope.success(name, res))
            adapter, state_path = self._adapter_and_state(args)
            if raw_before is not None:
                before_snap = load_snapshot(raw_before)
                after_snap, _ = adapter.observe(mode="compact")
                save_tracker(state_path, adapter.tracker)
            else:
                prev = adapter.tracker.previous
                curr = adapter.tracker.latest
                if curr is None:
                    raise InvalidArgsError("mobile_diff_snapshots requires 'before' or an existing observed snapshot")
                if prev is None:
                    prev = curr
                    curr, _ = adapter.observe(mode="compact")
                    save_tracker(state_path, adapter.tracker)
                before_snap, after_snap = prev, curr
            return self._text_block(Envelope.success(name, diff_snapshots(before_snap, after_snap)))

        if name == "mobile_assert_ui":
            assertions = args.get("assertions")
            if not isinstance(assertions, list) or not assertions:
                raise InvalidArgsError("mobile_assert_ui requires a non-empty 'assertions' list")
            raw_snap = args.get("snapshot")
            if raw_snap is not None:
                res = evaluate_ui_assertions(load_snapshot(raw_snap), assertions)
                return self._text_block(Envelope.success(name, res))
            adapter, state_path = self._adapter_and_state(args)
            if bool(args.get("refresh", True)) or adapter.tracker.latest is None:
                snap, _ = adapter.observe(mode="compact")
                save_tracker(state_path, adapter.tracker)
            else:
                snap = adapter.tracker.latest
            res = evaluate_ui_assertions(snap, assertions)
            return self._text_block(Envelope.success(name, res))

        if name == "mobile_files":
            act = str(args.get("action") or "").strip().lower()
            dev = str(args.get("device") or "").strip()
            if not dev:
                raise InvalidArgsError("mobile_files requires explicit 'device' (Android ADB serial)")
            if act == "ls":
                res = adb_files_ls(dev, str(args.get("remote_dir") or args.get("remote_path") or ""))
                return self._text_block(Envelope.success(name, res))
            if act == "pull":
                res = adb_files_pull(dev, str(args.get("remote_path") or ""), str(args.get("local_path") or ""))
                return self._text_block(Envelope.success(name, res))
            if act in {"push", "rm"}:
                lease = ensure_write_allowed("android", dev, task=f"mcp:files.{act}", lock_dir=self.lock_dir)
                try:
                    if act == "push":
                        res = adb_files_push(
                            dev,
                            str(args.get("local_path") or ""),
                            str(args.get("remote_path") or ""),
                            media_scan=bool(args.get("media_scan", False)),
                        )
                    else:
                        res = adb_files_rm(
                            dev,
                            str(args.get("remote_path") or ""),
                            yes=bool(args.get("yes", False)),
                        )
                finally:
                    lease.release()
                return self._text_block(Envelope.success(name, res))
            raise InvalidArgsError(f"Unsupported mobile_files action {act!r}")

        if name == "mobile_call":
            act = str(args.get("action") or "").strip().lower()
            dev = str(args.get("device") or "").strip()
            if not dev:
                raise InvalidArgsError("mobile_call requires explicit 'device' (Android ADB serial)")
            if act == "state":
                res = get_call_state(dev)
            elif act == "dial":
                res = dial_number(dev, str(args.get("number") or ""), lock_dir=self.lock_dir)
            elif act == "hangup":
                res = hangup_call(dev, lock_dir=self.lock_dir)
            elif act == "dtmf":
                res = send_dtmf(dev, str(args.get("digit") or ""), lock_dir=self.lock_dir)
            else:
                raise InvalidArgsError(f"Unsupported mobile_call action {act!r}")
            if res.get("state") == "BLOCKED":
                code = (
                    ErrorCode.MANUAL_TAKEOVER
                    if res.get("code") == str(ErrorCode.MANUAL_TAKEOVER)
                    else ErrorCode.LEASE_BUSY
                )
                raise LeaseError(str(res.get("error") or "device_lease_unavailable"), code=code)
            return self._text_block(Envelope.success(name, res))

        if name == "mobile_guard":
            act = str(args.get("action") or "").strip().lower()
            if act == "short_query":
                spec = TargetSpec(
                    str(args.get("name") or ""),
                    is_group=bool(args.get("is_group", False)),
                    rivals=[str(r) for r in (args.get("rivals") or [])],
                    rivals_complete=bool(args.get("rivals_complete", False)),
                )
                query = select_collision_free_short_query(spec)
                return self._text_block(
                    Envelope.success(name, {"short_query": query, "fallback_full": query is None})
                )
            if act == "verify_title":
                raw_lines = args.get("lines")
                if not isinstance(raw_lines, list):
                    raise InvalidArgsError("mobile_guard verify_title requires 'lines' array")
                spec = TargetSpec(
                    str(args.get("name") or ""),
                    is_group=bool(args.get("is_group", False)),
                    rivals=[str(r) for r in (args.get("rivals") or [])],
                    rivals_complete=bool(args.get("rivals_complete", False)),
                )
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                return self._text_block(
                    Envelope.success(name, {"matched": title_matches_target(lines, spec)})
                )
            if act == "verify_echo":
                raw_lines = args.get("lines")
                if not isinstance(raw_lines, list):
                    raise InvalidArgsError("mobile_guard verify_echo requires 'lines' array")
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                q = str(args.get("query") or "")
                is_short = bool(args.get("short", False))
                matched = (
                    verify_short_query_echo(lines, q)
                    if is_short
                    else verify_search_box_echo(lines, q)
                )
                return self._text_block(
                    Envelope.success(name, {"matched": matched, "short": is_short})
                )
            if act == "verify_share_exit":
                raw_lines = args.get("lines")
                if not isinstance(raw_lines, list):
                    raise InvalidArgsError("mobile_guard verify_share_exit requires 'lines' array")
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                fg_pkg = str(args.get("foreground_package") or "")
                fg_act = str(args.get("foreground_activity") or "")
                home_pkg = str(args.get("home_package") or "")
                target_app = str(args.get("target_app") or "")
                outside_acts = [str(a) for a in (args.get("outside_activities") or [])]
                outside = (bool(home_pkg) and fg_pkg == home_pkg) or (
                    bool(target_app)
                    and fg_pkg == target_app
                    and any(fg_act.endswith(suffix) for suffix in outside_acts)
                )
                sharing = is_share_ui_visible(lines)
                exited = bool(lines) and not sharing and outside
                return self._text_block(
                    Envelope.success(
                        name,
                        {
                            "exited": exited,
                            "outside_foreground": outside,
                            "share_ui_visible": sharing,
                        },
                    )
                )
            raise InvalidArgsError(f"Unsupported mobile_guard action {act!r}")

        if name == "mobile_trace_report":
            src: Any = args.get("trace_path") if args.get("trace_path") is not None else args.get("trace")
            if src is None:
                raise InvalidArgsError("mobile_trace_report requires 'trace_path' or 'trace'")
            res = compile_trace_report(
                src,
                journal_path=args.get("journal_path"),
                screenshots_dir=args.get("screenshots_dir"),
                out_path=args.get("out_path"),
                title=str(
                    args.get("title") or "agent-mobile-auto Visual Trace & PhaseJournal Audit Report"
                ),
                embed_screenshots=bool(args.get("embed_screenshots", True)),
                max_screenshot_width=int(args.get("max_screenshot_width", 720)),
                write_file=bool(args.get("write_file", True)),
                include_html=bool(args.get("include_html", False)),
            )
            return self._text_block(Envelope.success(name, res))

        if name == "mobile_uitree_diff":
            before_xml = args.get("before_xml")
            after_xml = args.get("after_xml")
            if before_xml is None or after_xml is None:
                raise InvalidArgsError("mobile_uitree_diff requires 'before_xml' and 'after_xml'")
            shift_lim = float(args.get("bounds_shift_threshold_px", PRE_TAP_MAX_SHIFT_PX))
            if (
                args.get("out_json_path") is not None
                or args.get("out_html_path") is not None
                or bool(args.get("include_html", False))
            ):
                res = compile_uitree_audit_report(
                    before_xml=before_xml,
                    after_xml=after_xml,
                    bounds_shift_threshold_px=shift_lim,
                    title=str(args.get("title") or "agent-mobile-auto Android UI Tree Drift Audit Card"),
                    out_json_path=args.get("out_json_path"),
                    out_html_path=args.get("out_html_path"),
                    include_html=bool(args.get("include_html", False)),
                )
            else:
                res = diff_android_uitree(before_xml, after_xml, bounds_shift_threshold_px=shift_lim)
            return self._text_block(Envelope.success(name, res))

        if name == "mobile_lint_playbook":
            pb = args.get("playbook")
            if pb is None:
                raise InvalidArgsError("mobile_lint_playbook requires 'playbook'")
            before_xml = args.get("before_xml")
            after_xml = args.get("after_xml")
            strict = bool(args.get("strict", False))
            if (
                (before_xml is not None and after_xml is not None)
                or args.get("out_json_path") is not None
                or args.get("out_html_path") is not None
                or bool(args.get("include_html", False))
            ):
                res = compile_uitree_audit_report(
                    before_xml=before_xml,
                    after_xml=after_xml,
                    playbook=pb,
                    strict=strict,
                    title=str(args.get("title") or "agent-mobile-auto Playbook Selector & Safety Audit Card"),
                    out_json_path=args.get("out_json_path"),
                    out_html_path=args.get("out_html_path"),
                    include_html=bool(args.get("include_html", False)),
                )
            else:
                res = lint_automation_playbook(pb, after_xml=after_xml, strict=strict)
            return self._text_block(Envelope.success(name, res))

        if name == "mobile_audit_logcat":
            pkg = str(args["package"]).strip() if args.get("package") else None
            fail_strict = not bool(args.get("allow_strict_mode", False))
            if args.get("log_text") is not None:
                res = audit_logcat(str(args["log_text"]), package=pkg, fail_on_strict_mode=fail_strict)
                return self._text_block(Envelope.success(name, res))
            if args.get("path") is not None:
                res = audit_logcat_file(str(args["path"]), package=pkg, fail_on_strict_mode=fail_strict)
                return self._text_block(Envelope.success(name, res))
            adapter, _ = self._adapter_and_state(args)
            if adapter.platform != "android":
                raise UnsupportedActionError("mobile_audit_logcat is only supported on Android devices")
            raw_log = adapter.dump_logcat(
                lines=int(args.get("lines", 1000)),
                clear=bool(args.get("clear", False)),
            )
            res = audit_logcat(raw_log, package=pkg, fail_on_strict_mode=fail_strict)
            return self._text_block(Envelope.success(name, res))

        adapter, state_path = self._adapter_and_state(args)

        if name == "mobile_doctor":
            hc = adapter.health_check()
            lease_st = DeviceLease(adapter.platform, adapter.device_id, lock_dir=self.lock_dir).status()
            return self._text_block(
                Envelope.success(
                    name,
                    {
                        "platform": adapter.platform,
                        "device_id": adapter.device_id,
                        "health": hc,
                        "capabilities": adapter.get_capabilities(),
                        "lease": lease_st,
                    },
                )
            )

        if name == "mobile_observe":
            snap, rendered = adapter.observe(
                mode=args.get("mode", "compact"),
                interactive_only=bool(args.get("interactive_only", False)),
            )
            save_tracker(state_path, adapter.tracker)
            obs_payload: dict[str, Any] = {
                "snapshot_id": snap.snapshot_id,
                "generation": snap.generation,
                "foreground_app": snap.foreground_app,
                "orientation": snap.orientation,
                "screen_size": list(snap.screen_size),
                "element_count": len(snap.elements),
                "rendered": rendered,
            }
            if getattr(adapter, "last_observe_degraded", False):
                obs_payload["degraded"] = True
                obs_payload["degraded_reason"] = str(
                    getattr(adapter, "last_observe_degraded_reason", "")
                )
            return self._text_block(Envelope.success(name, obs_payload))

        if name == "mobile_find":
            if args.get("locator") and is_semantic_locator(str(args["locator"])):
                snap, matches = adapter.find_locator(
                    str(args["locator"]),
                    refresh=bool(args.get("refresh", True)),
                )
            else:
                if bool(args.get("refresh", True)) or adapter.tracker.latest is None:
                    snap, _ = adapter.observe(mode="full")
                else:
                    snap = adapter.tracker.latest
                matches = snap.find(
                    text=args.get("text"),
                    exact=bool(args.get("exact", False)),
                    role=args.get("role"),
                    resource_id=args.get("resource_id"),
                    interactive_only=bool(args.get("interactive_only", False)),
                )
            save_tracker(state_path, adapter.tracker)
            return self._text_block(
                Envelope.success(
                    name,
                    {
                        "snapshot_id": snap.snapshot_id,
                        "count": len(matches),
                        "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                    },
                )
            )

        if name == "mobile_wait":
            snap, matches = adapter.wait_for(
                text=args.get("text"),
                exact=bool(args.get("exact", False)),
                role=args.get("role"),
                resource_id=args.get("resource_id"),
                app=args.get("app"),
                gone=bool(args.get("gone", False)),
                timeout_s=float(args.get("timeout_s", 10.0)),
            )
            save_tracker(state_path, adapter.tracker)
            return self._text_block(
                Envelope.success(
                    name,
                    {
                        "snapshot_id": snap.snapshot_id,
                        "foreground_app": snap.foreground_app,
                        "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                    },
                )
            )

        if name == "mobile_wait_stable":
            raw_assertions = args.get("assertions")
            has_pred = isinstance(raw_assertions, list) or any(
                args.get(k) for k in ("text", "role", "resource_id")
            )
            if has_pred:
                res = adapter.wait_until(
                    assertions=raw_assertions if isinstance(raw_assertions, list) else None,
                    text=args.get("text"),
                    exact=bool(args.get("exact", False)),
                    role=args.get("role"),
                    resource_id=args.get("resource_id"),
                    app=args.get("app"),
                    gone=bool(args.get("gone", False)),
                    settle_ms=float(args.get("stable_ms", 600.0)),
                    min_stable_samples=int(args.get("min_stable_samples", 2)),
                    timeout_s=float(args.get("timeout_s", 10.0)),
                    interval_s=float(args.get("interval_s", 0.25)),
                    check_frame=bool(args.get("check_frame", False)),
                    frame_threshold=int(args.get("frame_threshold", 2)),
                    ignore_bounds_jitter_px=int(args.get("ignore_bounds_jitter_px", 0)),
                    expected_app=args.get("app"),
                    abort_on_crash=bool(args.get("abort_on_crash", False)),
                    crash_package=args.get("crash_package"),
                )
            else:
                res = adapter.wait_stable(
                    stable_ms=float(args.get("stable_ms", 600.0)),
                    min_stable_samples=int(args.get("min_stable_samples", 2)),
                    timeout_s=float(args.get("timeout_s", 10.0)),
                    interval_s=float(args.get("interval_s", 0.25)),
                    check_frame=bool(args.get("check_frame", False)),
                    frame_threshold=int(args.get("frame_threshold", 2)),
                    ignore_bounds_jitter_px=int(args.get("ignore_bounds_jitter_px", 0)),
                    expected_app=args.get("app"),
                    abort_on_crash=bool(args.get("abort_on_crash", False)),
                    crash_package=args.get("crash_package"),
                )
            save_tracker(state_path, adapter.tracker)
            return self._text_block(Envelope.success(name, res.to_dict()))

        if name == "mobile_screenshot":
            fmt = str(args.get("format", "PNG")).upper()
            mime = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}.get(fmt, "image/png")
            max_w = args.get("max_width")
            if bool(args.get("som", False)):
                snap, img_bytes, marks = adapter.screenshot_som(
                    interactive_only=bool(args.get("interactive_only", True)),
                    max_width=int(max_w) if max_w else None,
                    image_format=fmt,  # type: ignore[arg-type]
                )
                save_tracker(state_path, adapter.tracker)
                meta = {
                    "snapshot_id": snap.snapshot_id,
                    "foreground_app": snap.foreground_app,
                    "som": True,
                    "mark_count": len(marks),
                    "marks": marks,
                    "bytes": len(img_bytes),
                }
            else:
                raw = adapter.screenshot()
                img_bytes = (
                    compress_screenshot(raw, max_width=int(max_w) if max_w else None, image_format=fmt)  # type: ignore[arg-type]
                    if (max_w or fmt != "PNG")
                    else raw
                )
                meta = {"som": False, "bytes": len(img_bytes)}
            return [
                {"type": "text", "text": json.dumps(Envelope.success(name, meta).to_dict(), ensure_ascii=False)},
                {"type": "image", "data": base64.b64encode(img_bytes).decode("ascii"), "mimeType": mime},
            ]

        if name == "mobile_app" and str(args.get("action", "")).lower() == "list":
            apps = adapter.list_apps()
            return self._text_block(Envelope.success(name, {"count": len(apps), "apps": apps}))

        # Mutating tools require exclusive DeviceLease
        needs_lease = True
        if name == "mobile_batch":
            steps = args.get("steps", [])
            needs_lease = batch_requires_write(steps if isinstance(steps, list) else [])

        lease = (
            ensure_write_allowed(adapter.platform, adapter.device_id, task=f"mcp:{name}", lock_dir=self.lock_dir)
            if needs_lease
            else None
        )
        try:
            if name == "mobile_tap":
                before_png = adapter.screenshot() if bool(args.get("verify_frame_change", False)) else None
                verify_opt = bool(args["verify_before_tap"]) if "verify_before_tap" in args else None
                orig_v = adapter.verify_before_tap
                if verify_opt is not None:
                    adapter.verify_before_tap = verify_opt
                try:
                    if args.get("locator"):
                        res = adapter.tap_locator(str(args["locator"]), refresh=True)
                    elif args.get("ref") and is_semantic_locator(str(args["ref"])):
                        res = adapter.tap_locator(str(args["ref"]), refresh=True)
                    elif args.get("ref"):
                        snap_id, ref_id = parse_scoped_ref(str(args["ref"]), args.get("snapshot_id"))
                        res = adapter.tap(ref_id, snap_id)
                    elif args.get("rx") is not None and args.get("ry") is not None:
                        res = adapter.tap_rel(float(args["rx"]), float(args["ry"]), args.get("snapshot_id"))
                    elif args.get("x") is not None and args.get("y") is not None and args.get("snapshot_id"):
                        res = adapter.tap_xy(int(args["x"]), int(args["y"]), str(args["snapshot_id"]))
                    else:
                        raise InvalidArgsError(
                            "mobile_tap requires 'locator', 'ref', ('rx','ry'), or ('x', 'y', 'snapshot_id')"
                        )
                finally:
                    adapter.verify_before_tap = orig_v
                if before_png is not None:
                    res.detail["frame_diff"] = adapter.verify_frame_change(before_png)
                data = res.to_dict()
            elif name == "mobile_long_press":
                raw_ref = str(args["ref"])
                if is_semantic_locator(raw_ref):
                    data = adapter.long_press_locator(raw_ref, duration_ms=int(args.get("duration_ms", 800))).to_dict()
                else:
                    snap_id, ref_id = parse_scoped_ref(raw_ref, args.get("snapshot_id"))
                    data = adapter.long_press(ref_id, snap_id, duration_ms=int(args.get("duration_ms", 800))).to_dict()
            elif name == "mobile_swipe":
                if all(args.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
                    data = adapter.swipe_xy(
                        int(args["x1"]),
                        int(args["y1"]),
                        int(args["x2"]),
                        int(args["y2"]),
                        duration_ms=int(args.get("duration_ms", 300)),
                    ).to_dict()
                elif args.get("direction"):
                    data = adapter.swipe(
                        args["direction"],
                        distance=float(args.get("distance", 0.5)),
                        duration_ms=int(args.get("duration_ms", 300)),
                    ).to_dict()
                else:
                    raise InvalidArgsError("mobile_swipe requires 'direction' or ('x1', 'y1', 'x2', 'y2')")
            elif name == "mobile_type":
                data = adapter.type_text(str(args["text"]), clear=bool(args.get("clear", False))).to_dict()
            elif name == "mobile_press_key":
                data = adapter.press_key(str(args["key"])).to_dict()
            elif name == "mobile_app":
                act = str(args["action"]).lower()
                app_id = str(args.get("app") or "").strip()
                if not app_id:
                    raise InvalidArgsError(f"mobile_app action={act!r} requires 'app'")
                data = (adapter.launch_app(app_id) if act == "launch" else adapter.stop_app(app_id)).to_dict()
            elif name == "mobile_open_url":
                data = adapter.open_url(str(args["url"]), app_id=args.get("app")).to_dict()
            elif name == "mobile_batch":
                data = execute_batch(
                    adapter,
                    args["steps"],
                    stop_on_error=bool(args.get("stop_on_error", True)),
                    receipt=bool(args.get("receipt", False)),
                    attempt_id=args.get("attempt_id"),
                )
            elif name == "mobile_exec":
                data = run_code(adapter, str(args["code"]))
            else:
                raise InvalidArgsError(f"Unknown MCP tool: {name!r}")

            save_tracker(state_path, adapter.tracker)
            return self._text_block(Envelope.success(name, data))
        finally:
            if lease is not None:
                lease.release()

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "agent-mobile-auto", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            result = self.call_tool(tool_name, tool_args if isinstance(tool_args, dict) else {})
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if req_id is None:
            return None

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> int:
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                else:
                    try:
                        resp = self.handle_message(msg) if isinstance(msg, dict) else None
                    except MobileAutoError as exc:
                        resp = {
                            "jsonrpc": "2.0",
                            "id": msg.get("id") if isinstance(msg, dict) else None,
                            "error": {"code": -32000, "message": str(exc)},
                        }
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
            return 0
        finally:
            self.pool.close_all()
