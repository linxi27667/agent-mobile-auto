"""Canonical JSON-envelope CLI entrypoint for agent-mobile-auto."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from agent_mobile_auto import __version__
from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions, load_snapshot
from agent_mobile_auto.daemon import (
    DEFAULT_IDLE_TIMEOUT_S,
    MobileDaemon,
    call_daemon,
    read_daemon_info,
    spawn_detached_daemon,
)
from agent_mobile_auto.engine import (
    adb_connect,
    adb_mdns_services,
    adb_pair,
    batch_requires_write,
    execute_batch,
    list_all_devices,
    load_tracker,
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
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.paths import default_state_path
from agent_mobile_auto.protocol import Envelope, parse_scoped_ref
from agent_mobile_auto.recorder import export_workflow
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


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _emit(env: Envelope) -> None:
    print(json.dumps(env.to_dict(), ensure_ascii=False, indent=2))


def _add_device_args(p: argparse.ArgumentParser, *, required: bool = True) -> None:
    p.add_argument("--platform", required=required, choices=["android", "ios"])
    p.add_argument("--device", required=required, help="Explicit Android ADB serial or iOS UDID")
    p.add_argument("--driver", choices=["u2", "adb"], default="u2", help="Android driver (default: u2)")
    p.add_argument("--wda-port", type=int, default=8100, help="Loopback WDA port for iOS (default: 8100)")
    p.add_argument("--wda-bundle-id", default=None, help="Optional iOS WDA runner bundle ID")
    p.add_argument("--signing-expires-at", default=None, help="Optional ISO-8601 iOS signing expiry timestamp")
    p.add_argument("--state", type=Path, default=None, help="Optional snapshot tracker state JSON path")
    p.add_argument("--lock-dir", type=Path, default=None, help="Optional exclusive lease lock directory")
    p.add_argument("--no-pre-tap-verify", action="store_true", help="Skip live pre-tap freshness check")
    p.add_argument("--no-daemon", action="store_true", help="Bypass running local daemon and connect directly")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-mobile",
        description="AI-native cross-platform mobile automation CLI & MCP server (Android + iOS)",
    )
    parser.add_argument("--version", action="version", version=f"agent-mobile-auto {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("devices", help="List connected Android and iOS devices")

    p_wifi = sub.add_parser("wifi", help="Pair, connect, or discover Android WLAN wireless debugging devices")
    wifi_sub = p_wifi.add_subparsers(dest="wifi_cmd", required=True)
    p_wpair = wifi_sub.add_parser("pair", help="Pair an Android 11+ device using wireless debugging pairing code")
    p_wpair.add_argument("endpoint", help="IP:PORT shown on the pairing dialog")
    p_wpair.add_argument("code", help="6-digit pairing code")
    p_wconn = wifi_sub.add_parser("connect", help="Connect to an Android wireless debugging IP:PORT")
    p_wconn.add_argument("endpoint", help="IP:PORT shown on the Wireless Debugging screen")
    p_wmdns = wifi_sub.add_parser("mdns", help="Discover Android wireless debugging endpoints on local LAN via mDNS")
    p_wmdns.add_argument(
        "--wait",
        type=float,
        default=2.0,
        help="Seconds to wait on cold start if initial mDNS list is empty (default: 2.0)",
    )

    p_files = sub.add_parser("files", help="Explicitly targeted Android ADB file push/pull/ls/rm primitives")
    files_sub = p_files.add_subparsers(dest="files_cmd", required=True)
    p_fp = files_sub.add_parser("push", help="Push a local file to a target Android device")
    p_fp.add_argument("--device", required=True, help="Explicit Android ADB serial")
    p_fp.add_argument("--lock-dir", type=Path, default=None, help="Optional exclusive lease lock directory")
    p_fp.add_argument("local_path", type=Path, help="Local source file path")
    p_fp.add_argument("remote_path", help="Remote POSIX destination file path")
    p_fp.add_argument("--media-scan", action="store_true", help="Trigger Android MediaScanner broadcast after push")
    p_fpl = files_sub.add_parser("pull", help="Pull a file from a target Android device")
    p_fpl.add_argument("--device", required=True, help="Explicit Android ADB serial")
    p_fpl.add_argument("remote_path", help="Remote POSIX source file path")
    p_fpl.add_argument("local_path", type=Path, help="Local destination file path")
    p_fls = files_sub.add_parser("ls", help="List entries inside a remote Android directory")
    p_fls.add_argument("--device", required=True, help="Explicit Android ADB serial")
    p_fls.add_argument("remote_dir", help="Remote POSIX directory path")
    p_frm = files_sub.add_parser("rm", help="Remove a single regular file on a target Android device")
    p_frm.add_argument("--device", required=True, help="Explicit Android ADB serial")
    p_frm.add_argument("--lock-dir", type=Path, default=None, help="Optional exclusive lease lock directory")
    p_frm.add_argument("remote_path", help="Remote POSIX file path")
    p_frm.add_argument("--yes", action="store_true", help="Required confirmation flag for file removal")

    p_call = sub.add_parser("call", help="Android telephony dial/hangup/state/dtmf with explicit serial")
    call_sub = p_call.add_subparsers(dest="call_cmd", required=True)
    p_cd = call_sub.add_parser("dial", help="Initiate call via ACTION_CALL under DeviceLease")
    p_cd.add_argument("--device", "--serial", dest="serial", required=True, help="Explicit Android ADB serial")
    p_cd.add_argument("--number", required=True, help="Destination phone number")
    p_cd.add_argument("--lock-dir", type=Path, default=None)
    p_ch = call_sub.add_parser("hangup", help="Hang up call via KEYCODE_ENDCALL under DeviceLease")
    p_ch.add_argument("--device", "--serial", dest="serial", required=True, help="Explicit Android ADB serial")
    p_ch.add_argument("--lock-dir", type=Path, default=None)
    p_cs = call_sub.add_parser("state", help="Read-only query of telephony.registry call state")
    p_cs.add_argument("--device", "--serial", dest="serial", required=True, help="Explicit Android ADB serial")
    p_cdt = call_sub.add_parser("dtmf", help="Send DTMF digit keyevent under DeviceLease")
    p_cdt.add_argument("--device", "--serial", dest="serial", required=True, help="Explicit Android ADB serial")
    p_cdt.add_argument("--digit", required=True, help="DTMF digit (0-9, *, #)")
    p_cdt.add_argument("--lock-dir", type=Path, default=None)

    p_doc = sub.add_parser("doctor", help="Check device health, capabilities, and lease state")
    _add_device_args(p_doc)

    p_obs = sub.add_parser("observe", help="Capture UI snapshot (compact L1, diff L2, or full XML)")
    _add_device_args(p_obs)
    p_obs.add_argument("--mode", choices=["compact", "diff", "full"], default="compact")
    p_obs.add_argument("-i", "--interactive", action="store_true", help="Only render interactive elements")
    p_obs.add_argument("--raw", action="store_true", help="Print rendered snapshot text without JSON envelope")

    p_find = sub.add_parser("find", help="Search UI elements by semantic locator, text, role, or resource-id")
    _add_device_args(p_find)
    p_find.add_argument("locator", nargs="?", default=None, help="Optional semantic locator e.g. role:Button[name='OK']")
    p_find.add_argument("--text", default=None)
    p_find.add_argument("--exact", action="store_true")
    p_find.add_argument("--role", default=None)
    p_find.add_argument("--resource-id", default=None)
    p_find.add_argument("-i", "--interactive", action="store_true")
    p_find.add_argument("--no-refresh", action="store_true", help="Search cached snapshot instead of live observe")

    p_wait = sub.add_parser("wait", help="Wait for an element or foreground app to appear (or disappear)")
    _add_device_args(p_wait)
    p_wait.add_argument("--text", default=None)
    p_wait.add_argument("--exact", action="store_true")
    p_wait.add_argument("--role", default=None)
    p_wait.add_argument("--resource-id", default=None)
    p_wait.add_argument("--app", default=None)
    p_wait.add_argument("--gone", action="store_true", help="Wait until condition no longer matches")
    p_wait.add_argument("--timeout", type=float, default=10.0)
    p_wait.add_argument("--interval", type=float, default=0.4)

    p_wstable = sub.add_parser(
        "wait-stable",
        help="Wait deterministically until consecutive UI snapshots (+ optional frame dHash) settle",
    )
    _add_device_args(p_wstable)
    p_wstable.add_argument("--stable-ms", type=float, default=600.0, help="Debounce settle window in ms (default: 600)")
    p_wstable.add_argument("--min-samples", type=int, default=2, help="Minimum consecutive stable samples (default: 2)")
    p_wstable.add_argument("--timeout", type=float, default=10.0, help="Timeout in seconds (default: 10)")
    p_wstable.add_argument("--interval", type=float, default=0.25, help="Poll interval in seconds (default: 0.25)")
    p_wstable.add_argument("--check-frame", action="store_true", help="Also require perceptual frame dHash stability")
    p_wstable.add_argument("--frame-threshold", type=int, default=2, help="Max dHash Hamming distance for frame settle")
    p_wstable.add_argument("--jitter-px", type=int, default=0, help="Optional bounds jitter tolerance in pixels")
    p_wstable.add_argument("--app", default=None, help="Optional expected foreground package/bundle ID")
    p_wstable.add_argument("--text", default=None, help="Optional text condition (uses wait_until + settle_ms)")
    p_wstable.add_argument("--exact", action="store_true")
    p_wstable.add_argument("--role", default=None)
    p_wstable.add_argument("--resource-id", default=None)
    p_wstable.add_argument("--gone", action="store_true")
    p_wstable.add_argument("--assertions", default=None, help="Optional JSON assertions array for wait_until")
    p_wstable.add_argument("--abort-on-crash", action="store_true", help="Abort immediately on Android Logcat fatal/ANR/OOM")
    p_wstable.add_argument("--crash-package", default=None, help="Optional Android package filter for crash abort")

    p_shot = sub.add_parser("screenshot", help="Capture raw or Set-of-Mark (SoM) annotated screenshot")
    _add_device_args(p_shot)
    p_shot.add_argument("--out", type=Path, default=None, help="Output image file path")
    p_shot.add_argument("--som", action="store_true", help="Draw numbered [eXX] Set-of-Mark bounding boxes")
    p_shot.add_argument("--all-elements", action="store_true", help="Include non-interactive elements in SoM")
    p_shot.add_argument("--max-width", type=int, default=None, help="Resize image width to reduce vision tokens")
    p_shot.add_argument("--format", choices=["PNG", "JPEG", "WEBP"], default="PNG")

    p_tap = sub.add_parser("tap", help="Tap a semantic locator, scoped ref, or pixel/relative coordinate")
    _add_device_args(p_tap)
    p_tap.add_argument("target", nargs="?", default=None, help="Semantic locator ('role:Button[name=\"OK\"]') or scoped ref ('@snap-1-0001:e03')")
    p_tap.add_argument("--ref", default=None)
    p_tap.add_argument("--snapshot-id", default=None)
    p_tap.add_argument("--x", type=int, default=None)
    p_tap.add_argument("--y", type=int, default=None)
    p_tap.add_argument("--rx", type=float, default=None, help="Normalized X coordinate in [0.0, 1.0]")
    p_tap.add_argument("--ry", type=float, default=None, help="Normalized Y coordinate in [0.0, 1.0]")
    p_tap.add_argument("--verify-frame-change", action="store_true", help="Compare dHash before/after tap")

    p_lp = sub.add_parser("long-press", help="Long-press a semantic locator or scoped element ref")
    _add_device_args(p_lp)
    p_lp.add_argument("target", nargs="?", default=None, help="Semantic locator or scoped ref")
    p_lp.add_argument("--ref", default=None)
    p_lp.add_argument("--snapshot-id", default=None)
    p_lp.add_argument("--duration-ms", type=int, default=800)

    p_swipe = sub.add_parser("swipe", help="Swipe screen in a direction or between pixel coordinates")
    _add_device_args(p_swipe)
    p_swipe.add_argument("--direction", default=None, choices=["up", "down", "left", "right"])
    p_swipe.add_argument("--distance", type=float, default=0.5)
    p_swipe.add_argument("--duration-ms", type=int, default=300)
    p_swipe.add_argument("--x1", type=int, default=None)
    p_swipe.add_argument("--y1", type=int, default=None)
    p_swipe.add_argument("--x2", type=int, default=None)
    p_swipe.add_argument("--y2", type=int, default=None)

    p_type = sub.add_parser("type", help="Type Unicode text into the focused element")
    _add_device_args(p_type)
    p_type.add_argument("--text", default=None)
    p_type.add_argument("--stdin", action="store_true", help="Read text payload from stdin")
    p_type.add_argument("--clear", action="store_true")

    p_key = sub.add_parser("press-key", help="Press device key (home, back, enter, delete, volume_up, ...)")
    _add_device_args(p_key)
    p_key.add_argument("--key", required=True)

    p_launch = sub.add_parser("launch", help="Launch app by package or bundle ID")
    _add_device_args(p_launch)
    p_launch.add_argument("--app", required=True)

    p_stop = sub.add_parser("stop", help="Stop app by package or bundle ID")
    _add_device_args(p_stop)
    p_stop.add_argument("--app", required=True)

    p_url = sub.add_parser("open-url", help="Open a Deep-Link URI or Android intent action directly")
    _add_device_args(p_url)
    p_url.add_argument("--url", required=True, help="URI (https://..., weixin://...) or Android intent action")
    p_url.add_argument("--app", default=None, help="Optional target Android package")

    p_apps = sub.add_parser("apps", help="List installed applications")
    _add_device_args(p_apps)

    p_home = sub.add_parser("home", help="Press Home button")
    _add_device_args(p_home)

    p_back = sub.add_parser("back", help="Press global Back button (Android only)")
    _add_device_args(p_back)

    p_batch = sub.add_parser("batch", help="Execute a JSON array of actions in one live session")
    _add_device_args(p_batch)
    p_batch.add_argument("--stdin", action="store_true", help="Read batch JSON steps from stdin")
    p_batch.add_argument("--file", type=Path, default=None, help="Read batch JSON steps from file")
    p_batch.add_argument("--continue-on-error", action="store_true")
    p_batch.add_argument("--receipt", action="store_true", help="Return compact status and timing receipt only")
    p_batch.add_argument("--attempt-id", default=None, help="Optional attempt ID echoed back in receipts and failures")

    p_guard = sub.add_parser("guard", help="Offline reliability guards: short-query collision check, title/echo & share-exit verification")
    g_sub = p_guard.add_subparsers(dest="guard_cmd", required=True)
    p_gsq = g_sub.add_parser("short-query", help="Compute a collision-free short search query from target name + rival list")
    p_gsq.add_argument("--name", required=True)
    p_gsq.add_argument("--group", action="store_true")
    p_gsq.add_argument("--rivals-json", default="[]", help="JSON array of rival names")
    p_gsq.add_argument("--rivals-complete", action="store_true")
    p_gvt = g_sub.add_parser("verify-title", help="Verify active screen title bar matches target with zero ambiguity")
    p_gvt.add_argument("--name", required=True)
    p_gvt.add_argument("--group", action="store_true")
    p_gvt.add_argument("--rivals-json", default="[]")
    p_gvt.add_argument("--rivals-complete", action="store_true")
    p_gvt.add_argument("--lines-json", required=True, help="JSON array of {text, score, x, y} OCR lines")
    p_gve = g_sub.add_parser("verify-echo", help="Verify search-box OCR echo matches pasted query")
    p_gve.add_argument("--query", required=True)
    p_gve.add_argument("--short", action="store_true", help="Require strict whole-line match for short queries")
    p_gve.add_argument("--lines-json", required=True)
    p_gse = g_sub.add_parser("verify-share-exit", help="Evaluate positive-proof share-sheet exit condition")
    p_gse.add_argument("--target-app", required=True)
    p_gse.add_argument("--home-package", required=True)
    p_gse.add_argument("--foreground-package", required=True)
    p_gse.add_argument("--foreground-activity", required=True)
    p_gse.add_argument("--outside-activity", action="append", default=[])
    p_gse.add_argument("--lines-json", required=True)

    p_exec = sub.add_parser("exec", help="Code-First runner: execute conditional Python workflow in one session")
    _add_device_args(p_exec)
    p_exec.add_argument("--code", default=None, help="Inline Python snippet using the injected 'mobile' facade")
    p_exec.add_argument("--file", type=Path, default=None, help="Read Python workflow snippet from file")
    p_exec.add_argument("--stdin", action="store_true", help="Read Python workflow snippet from stdin")

    p_learn = sub.add_parser("learnings", help="Inspect or save structured per-app learnings profiles")
    learn_sub = p_learn.add_subparsers(dest="learn_cmd", required=True)
    learn_sub.add_parser("list", help="List all built-in and user app learnings")
    p_lshow = learn_sub.add_parser("show", help="Show learning profile for a specific package / bundle ID")
    p_lshow.add_argument("app_id")
    p_lsave = learn_sub.add_parser("save", help="Save an AppLearning JSON profile from --stdin or --file")
    p_lsave.add_argument("--stdin", action="store_true")
    p_lsave.add_argument("--file", type=Path, default=None)

    p_lease = sub.add_parser("lease", help="Inspect or manage exclusive device lease / manual takeover")
    p_lease.add_argument("--platform", required=True, choices=["android", "ios"])
    p_lease.add_argument("--device", required=True)
    p_lease.add_argument("--lock-dir", type=Path, default=None)
    p_lease.add_argument("--owner", default="human")
    p_lease.add_argument("--task", default="manual-takeover")
    grp = p_lease.add_mutually_exclusive_group()
    grp.add_argument("--status", action="store_true")
    grp.add_argument("--manual", action="store_true")
    grp.add_argument("--release", action="store_true")
    grp.add_argument("--recover", action="store_true")

    p_mcp = sub.add_parser("mcp", help="Run built-in MCP server over stdio")
    p_mcp.add_argument("--lock-dir", type=Path, default=None)
    p_mcp.add_argument("--state-dir", type=Path, default=None)

    p_daemon = sub.add_parser("daemon", help="Manage loopback hot-connection daemon (zero idle overhead)")
    d_sub = p_daemon.add_subparsers(dest="daemon_cmd", required=True)
    p_dstart = d_sub.add_parser("start", help="Start detached background daemon on 127.0.0.1")
    p_dstart.add_argument("--port", type=int, default=0)
    p_dstart.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_S)
    p_dstart.add_argument("--data-dir", type=Path, default=None)
    p_dstop = d_sub.add_parser("stop", help="Stop running background daemon")
    p_dstop.add_argument("--data-dir", type=Path, default=None)
    p_dstat = d_sub.add_parser("status", help="Inspect running background daemon status and warm sessions")
    p_dstat.add_argument("--data-dir", type=Path, default=None)
    p_dserve = d_sub.add_parser("serve", help="Run daemon in foreground (used internally by 'daemon start')")
    p_dserve.add_argument("--port", type=int, default=0)
    p_dserve.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_S)
    p_dserve.add_argument("--data-dir", type=Path, default=None)

    sub.add_parser("skill", help="Print the built-in AI Agent SKILL.md playbook")

    p_diff = sub.add_parser("diff-snapshot", help="Compute deterministic diff between two UI snapshots")
    _add_device_args(p_diff, required=False)
    p_diff.add_argument("--before", type=Path, default=None, help="Before snapshot JSON/XML file")
    p_diff.add_argument("--after", type=Path, default=None, help="After snapshot JSON/XML file (or omit for live observe)")

    p_assert = sub.add_parser("assert-ui", help="Evaluate deterministic UI assertions on a snapshot or live device")
    _add_device_args(p_assert, required=False)
    p_assert.add_argument("--snapshot", type=Path, default=None, help="Optional offline snapshot JSON/XML file")
    p_assert.add_argument("--assertions", default=None, help="Assertions JSON string or path to assertions JSON file")
    p_assert.add_argument("--file", type=Path, default=None, help="Read assertions JSON from file")
    p_assert.add_argument("--stdin", action="store_true", help="Read assertions JSON from stdin")
    p_assert.add_argument("--text-exists", action="append", default=[], help="Quick assertion: text exists")
    p_assert.add_argument("--text-absent", action="append", default=[], help="Quick assertion: text absent")
    p_assert.add_argument("--id-exists", action="append", default=[], help="Quick assertion: resource_id exists")
    p_assert.add_argument("--package", default=None, help="Quick assertion: foreground package equals")
    p_assert.add_argument("--no-refresh", action="store_true", help="Use cached tracker snapshot instead of live observe")

    p_logcat = sub.add_parser("logcat-audit", help="Audit Android logcat text or live device logs for crashes/ANRs/OOMs")
    _add_device_args(p_logcat, required=False)
    p_logcat.add_argument("--file", type=Path, default=None, help="Path to offline Android logcat dump")
    p_logcat.add_argument("--stdin", action="store_true", help="Read Android logcat dump from stdin")
    p_logcat.add_argument("--package", default=None, help="Optional Android package filter")
    p_logcat.add_argument("--lines", type=int, default=1000, help="Tail line count for live adb logcat (default: 1000)")
    p_logcat.add_argument("--clear", action="store_true", help="Clear logcat buffer after live capture")
    p_logcat.add_argument("--allow-strict-mode", action="store_true", help="Do not fail exit status on StrictMode violations")

    p_export = sub.add_parser("export-workflow", help="Compile recorded action trace to JSON pipeline or Python replay script")
    p_export.add_argument("--file", type=Path, default=None, help="Input recorded trace JSON file")
    p_export.add_argument("--stdin", action="store_true", help="Read recorded trace JSON from stdin")
    p_export.add_argument("--format", choices=["json", "python"], default="json", help="Compiled output format (default: json)")
    p_export.add_argument("--name", default="recorded_workflow", help="Workflow name embedded in output")
    p_export.add_argument("--out", type=Path, default=None, help="Optional output file path")
    p_export.add_argument("--skip-failed", action="store_true", help="Skip trace steps marked ok=false")
    p_export.add_argument("--continue-on-error", action="store_true", help="Set stop_on_error=false on JSON pipeline")
    p_export.add_argument("--raw", action="store_true", help="Print compiled workflow directly without JSON envelope")

    p_trep = sub.add_parser(
        "trace-report",
        help="Compile PhaseJournal / trace JSONL + screenshots into a zero-CDN interactive HTML audit report",
    )
    p_trep.add_argument("trace_path", type=Path, nargs="?", default=None, help="Input trace or PhaseJournal JSONL/JSON file")
    p_trep.add_argument("--file", type=Path, default=None, help="Optional alias for input trace file")
    p_trep.add_argument("--journal", type=Path, default=None, help="Optional companion PhaseJournal JSONL file")
    p_trep.add_argument("--screenshots-dir", type=Path, default=None, help="Optional directory to resolve relative screenshot paths")
    p_trep.add_argument("--out", type=Path, default=None, help="Output standalone HTML path")
    p_trep.add_argument("--title", default="agent-mobile-auto Visual Trace & PhaseJournal Audit Report")
    p_trep.add_argument("--max-screenshot-width", type=int, default=720)
    p_trep.add_argument("--no-embed-screenshots", action="store_true", help="Skip base64 embedding of screenshot files")
    p_trep.add_argument("--summary-only", action="store_true", help="Return parsed summary JSON without writing HTML")

    p_udiff = sub.add_parser(
        "uitree-diff",
        help="Offline Android uiautomator XML hierarchy diff and resource-id/content-desc/bounds drift inventory",
    )
    p_udiff.add_argument("before_xml", type=Path, help="Baseline Android uiautomator XML dump file")
    p_udiff.add_argument("after_xml", type=Path, help="Updated Android uiautomator XML dump file")
    p_udiff.add_argument(
        "--shift-limit-px",
        type=float,
        default=PRE_TAP_MAX_SHIFT_PX,
        help="Bounds center shift threshold in pixels (default: 24.0)",
    )
    p_udiff.add_argument("--out-json", type=Path, default=None, help="Optional JSON audit report output path")
    p_udiff.add_argument("--out-html", type=Path, default=None, help="Optional zero-CDN HTML audit card output path")
    p_udiff.add_argument("--title", default="agent-mobile-auto Android UI Tree Drift Audit Card")

    p_lint = sub.add_parser(
        "lint-playbook",
        help="Static selector & safety linter for mobile automation playbooks (+ optional XML drift cross-check)",
    )
    p_lint.add_argument("playbook", type=Path, nargs="?", default=None, help="Path to automation playbook JSON file")
    p_lint.add_argument("--file", type=Path, default=None, help="Optional alias for playbook JSON path")
    p_lint.add_argument("--stdin", action="store_true", help="Read playbook JSON from stdin")
    p_lint.add_argument("--before-xml", type=Path, default=None, help="Optional baseline Android XML for cross-check")
    p_lint.add_argument("--after-xml", type=Path, default=None, help="Optional updated Android XML for cross-check")
    p_lint.add_argument("--strict", action="store_true", help="Fail on any medium/low finding as well")
    p_lint.add_argument("--out-json", type=Path, default=None, help="Optional JSON audit report output path")
    p_lint.add_argument("--out-html", type=Path, default=None, help="Optional zero-CDN HTML audit card output path")
    p_lint.add_argument("--title", default="agent-mobile-auto Playbook Selector & Safety Audit Card")

    return parser


def _parse_cli_assertions(args: argparse.Namespace) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    raw_payload: str | None = None
    if getattr(args, "file", None) is not None:
        if not args.file.is_file():
            raise InvalidArgsError(f"Assertions file not found: {args.file}")
        raw_payload = args.file.read_text(encoding="utf-8")
    elif getattr(args, "stdin", False):
        raw_payload = sys.stdin.read()
    elif getattr(args, "assertions", None) is not None:
        spec_str = str(args.assertions).strip()
        if spec_str and not spec_str.startswith(("[", "{")) and Path(spec_str).is_file():
            raw_payload = Path(spec_str).read_text(encoding="utf-8")
        else:
            raw_payload = spec_str

    if raw_payload is not None:
        if not raw_payload.strip():
            raise InvalidArgsError("Assertions payload must not be empty")
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Assertions JSON is invalid: {exc}") from exc
        if isinstance(parsed, dict) and isinstance(parsed.get("assertions"), list):
            items.extend(parsed["assertions"])
        elif isinstance(parsed, list):
            items.extend(parsed)
        else:
            raise InvalidArgsError("Assertions input must be a JSON array or {'assertions': [...]}")

    for txt in getattr(args, "text_exists", []) or []:
        items.append({"type": "text_exists", "text": txt})
    for txt in getattr(args, "text_absent", []) or []:
        items.append({"type": "text_absent", "text": txt})
    for rid in getattr(args, "id_exists", []) or []:
        items.append({"type": "id_exists", "resource_id": rid})
    if getattr(args, "package", None):
        items.append({"type": "package_equals", "package": str(args.package)})

    if not items:
        raise InvalidArgsError(
            "assert-ui requires assertions via --assertions, --file, --stdin, or quick flags"
        )
    return items


def _try_forward_to_daemon(cmd: str, args: argparse.Namespace) -> int | None:
    """Transparently reuse a running loopback daemon when using default state/lock paths."""
    if getattr(args, "no_daemon", False):
        return None
    if not getattr(args, "platform", None) or not getattr(args, "device", None):
        return None
    if getattr(args, "lock_dir", None) is not None or getattr(args, "state", None) is not None:
        return None
    info = read_daemon_info()
    if info is None:
        return None
    params: dict[str, Any] = {
        "platform": args.platform,
        "device": args.device,
        "driver": args.driver,
        "wda_port": args.wda_port,
        "wda_bundle_id": args.wda_bundle_id,
        "signing_expires_at": args.signing_expires_at,
        "verify_before_tap": not args.no_pre_tap_verify,
    }
    resolved_steps: list[dict[str, Any]] | None = None
    if cmd == "observe":
        params.update({"mode": args.mode, "interactive_only": args.interactive})
    elif cmd == "find":
        params.update(
            {
                "locator": args.locator,
                "text": args.text,
                "exact": args.exact,
                "role": args.role,
                "resource_id": args.resource_id,
                "interactive_only": args.interactive,
                "refresh": not args.no_refresh,
            }
        )
    elif cmd == "wait":
        params.update(
            {
                "text": args.text,
                "exact": args.exact,
                "role": args.role,
                "resource_id": args.resource_id,
                "app": args.app,
                "gone": args.gone,
                "timeout_s": args.timeout,
                "interval_s": args.interval,
            }
        )
    elif cmd == "screenshot":
        params.update(
            {
                "out": str(args.out.resolve()) if args.out is not None else None,
                "som": args.som,
                "interactive_only": not args.all_elements,
                "max_width": args.max_width,
                "format": args.format,
            }
        )
    elif cmd == "tap":
        params.update(
            {
                "target": args.target,
                "ref": args.ref,
                "snapshot_id": args.snapshot_id,
                "x": args.x,
                "y": args.y,
                "rx": args.rx,
                "ry": args.ry,
                "verify_frame_change": args.verify_frame_change,
            }
        )
    elif cmd == "long-press":
        params.update(
            {
                "target": args.target,
                "ref": args.ref,
                "snapshot_id": args.snapshot_id,
                "duration_ms": args.duration_ms,
            }
        )
    elif cmd == "swipe":
        if all(getattr(args, k, None) is not None for k in ("x1", "y1", "x2", "y2")):
            params.update(
                {
                    "x1": args.x1,
                    "y1": args.y1,
                    "x2": args.x2,
                    "y2": args.y2,
                    "duration_ms": args.duration_ms,
                }
            )
        else:
            params.update(
                {
                    "direction": args.direction,
                    "distance": args.distance,
                    "duration_ms": args.duration_ms,
                }
            )
    elif cmd == "type":
        text_val = sys.stdin.read() if args.stdin else args.text
        if text_val is None:
            return None
        params.update({"text": text_val, "clear": args.clear})
    elif cmd == "press-key":
        params.update({"key": args.key})
    elif cmd in {"launch", "stop"}:
        params.update({"app": args.app})
    elif cmd == "open-url":
        params.update({"url": args.url, "app": args.app})
    elif cmd == "batch":
        if getattr(args, "receipt", False) and not info.get("batch_receipt"):
            return None
        raw_batch = args.file.read_text(encoding="utf-8") if args.file else (sys.stdin.read() if args.stdin else "")
        if not raw_batch.strip():
            return None
        parsed = json.loads(raw_batch)
        resolved_steps = parsed["steps"] if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list) else parsed
        params.update(
            {
                "steps": resolved_steps,
                "stop_on_error": not args.continue_on_error,
                "receipt": bool(getattr(args, "receipt", False)),
                "attempt_id": getattr(args, "attempt_id", None),
            }
        )
    elif cmd == "exec":
        snippet = args.file.read_text(encoding="utf-8") if args.file else (sys.stdin.read() if args.stdin else args.code)
        if not snippet:
            return None
        params.update({"code": snippet})
    elif cmd == "assert-ui":
        if getattr(args, "snapshot", None) is not None:
            return None
        params.update({"assertions": _parse_cli_assertions(args), "refresh": not args.no_refresh})
    elif cmd == "diff-snapshot":
        if getattr(args, "after", None) is not None:
            return None
        params.update(
            {
                "before": str(args.before.resolve()) if args.before is not None else None,
                "after": None,
            }
        )
    elif cmd == "logcat-audit":
        if getattr(args, "file", None) is not None or getattr(args, "stdin", False) or getattr(args, "allow_strict_mode", False):
            return None
        params.update({"package": args.package, "lines": args.lines, "clear": args.clear})

    read_only = cmd in {
        "doctor",
        "observe",
        "find",
        "wait",
        "screenshot",
        "apps",
        "assert-ui",
        "diff-snapshot",
        "logcat-audit",
    } or (cmd == "batch" and not batch_requires_write(resolved_steps or []))
    res = call_daemon(cmd, params, timeout=120.0, info=info, mutating=not read_only)
    if res is None:
        return None
    env_dict, exit_code = res
    if cmd == "observe" and getattr(args, "raw", False) and env_dict.get("ok"):
        print(env_dict["data"]["rendered"])
    else:
        compact = cmd == "batch" and bool(getattr(args, "receipt", False))
        print(json.dumps(env_dict, ensure_ascii=False, indent=None if compact else 2))
    return exit_code


def _load_builtin_skill() -> str:
    pkg_skill = Path(__file__).resolve().parents[2] / "skills" / "agent-mobile-auto" / "SKILL.md"
    if pkg_skill.is_file():
        return pkg_skill.read_text(encoding="utf-8")
    return (
        "# agent-mobile-auto\n\n"
        "1. Run `agent-mobile devices` and pick an explicit `--platform` + `--device`.\n"
        "2. Run `agent-mobile doctor` to verify health, capabilities, and lease.\n"
        "3. Run `agent-mobile observe --mode compact -i` (or `screenshot --som`).\n"
        "4. Act using scoped refs (`agent-mobile tap @snap-1-0001:e03`) or `batch --stdin`.\n"
        "5. Never retry `NEEDS_REVIEW` blindly; always re-observe first.\n"
    )


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    if cmd == "devices":
        _emit(Envelope.success("devices", list_all_devices()))
        return 0

    if cmd == "wifi":
        try:
            if args.wifi_cmd == "pair":
                res = adb_pair(args.endpoint, args.code)
                _emit(Envelope.success("wifi.pair", res))
                return 0 if res["ok"] else 1
            if args.wifi_cmd == "connect":
                res = adb_connect(args.endpoint)
                _emit(Envelope.success("wifi.connect", res))
                return 0 if res["ok"] else 1
            services = adb_mdns_services(wait_seconds=args.wait)
            _emit(Envelope.success("wifi.mdns", {"count": len(services), "services": services}))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("wifi", exc))
            return 1

    if cmd == "files":
        try:
            if args.files_cmd == "push":
                lease = ensure_write_allowed(
                    "android", args.device, task="cli:files.push", lock_dir=args.lock_dir
                )
                try:
                    res = adb_files_push(
                        args.device,
                        args.local_path,
                        args.remote_path,
                        media_scan=bool(args.media_scan),
                    )
                finally:
                    lease.release()
            elif args.files_cmd == "pull":
                res = adb_files_pull(args.device, args.remote_path, args.local_path)
            elif args.files_cmd == "ls":
                res = adb_files_ls(args.device, args.remote_dir)
            elif args.files_cmd == "rm":
                lease = ensure_write_allowed(
                    "android", args.device, task="cli:files.rm", lock_dir=args.lock_dir
                )
                try:
                    res = adb_files_rm(args.device, args.remote_path, yes=bool(args.yes))
                finally:
                    lease.release()
            else:
                raise InvalidArgsError(f"Unknown files subcommand: {args.files_cmd}")
            _emit(Envelope.success(f"files.{args.files_cmd}", res))
            return 0 if res.get("ok") else 1
        except LeaseError as exc:
            _emit(Envelope.failure(f"files.{args.files_cmd}", exc))
            return exc.exit_code
        except Exception as exc:
            _emit(Envelope.failure(f"files.{args.files_cmd}", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "call":
        try:
            if args.call_cmd == "state":
                res = get_call_state(args.serial)
            elif args.call_cmd == "dial":
                res = dial_number(args.serial, args.number, lock_dir=args.lock_dir)
            elif args.call_cmd == "hangup":
                res = hangup_call(args.serial, lock_dir=args.lock_dir)
            elif args.call_cmd == "dtmf":
                res = send_dtmf(args.serial, args.digit, lock_dir=args.lock_dir)
            else:
                raise InvalidArgsError(f"Unknown call subcommand: {args.call_cmd}")
            if res.get("state") == "BLOCKED":
                err_code = (
                    ErrorCode.MANUAL_TAKEOVER
                    if res.get("code") == str(ErrorCode.MANUAL_TAKEOVER)
                    else ErrorCode.LEASE_BUSY
                )
                err = LeaseError(str(res.get("error") or "device_lease_unavailable"), code=err_code)
                _emit(Envelope.failure(f"call.{args.call_cmd}", err))
                return err.exit_code
            _emit(Envelope.success(f"call.{args.call_cmd}", res))
            return 0 if res.get("ok") else 1
        except ValueError as exc:
            _emit(Envelope.failure(f"call.{args.call_cmd}", InvalidArgsError(str(exc))))
            return 1
        except Exception as exc:
            _emit(Envelope.failure(f"call.{args.call_cmd}", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "skill":
        print(_load_builtin_skill())
        return 0

    if cmd == "guard":
        try:
            if args.guard_cmd == "short-query":
                rivals = json.loads(args.rivals_json)
                if not isinstance(rivals, list):
                    raise InvalidArgsError("--rivals-json must decode to a JSON array")
                spec = TargetSpec(
                    args.name,
                    is_group=bool(args.group),
                    rivals=[str(r) for r in rivals],
                    rivals_complete=bool(args.rivals_complete),
                )
                query = select_collision_free_short_query(spec)
                _emit(Envelope.success("guard.short-query", {"short_query": query, "fallback_full": query is None}))
                return 0
            if args.guard_cmd == "verify-title":
                rivals = json.loads(args.rivals_json)
                raw_lines = json.loads(args.lines_json)
                if not isinstance(rivals, list) or not isinstance(raw_lines, list):
                    raise InvalidArgsError("--rivals-json and --lines-json must decode to JSON arrays")
                spec = TargetSpec(
                    args.name,
                    is_group=bool(args.group),
                    rivals=[str(r) for r in rivals],
                    rivals_complete=bool(args.rivals_complete),
                )
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                matched = title_matches_target(lines, spec)
                _emit(Envelope.success("guard.verify-title", {"matched": matched}))
                return 0 if matched else 1
            if args.guard_cmd == "verify-echo":
                raw_lines = json.loads(args.lines_json)
                if not isinstance(raw_lines, list):
                    raise InvalidArgsError("--lines-json must decode to a JSON array")
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                matched = (
                    verify_short_query_echo(lines, args.query)
                    if args.short
                    else verify_search_box_echo(lines, args.query)
                )
                _emit(Envelope.success("guard.verify-echo", {"matched": matched, "short": bool(args.short)}))
                return 0 if matched else 1
            if args.guard_cmd == "verify-share-exit":
                raw_lines = json.loads(args.lines_json)
                if not isinstance(raw_lines, list):
                    raise InvalidArgsError("--lines-json must decode to a JSON array")
                lines = [ScreenLine.from_dict(item) for item in raw_lines]
                fg_pkg = str(args.foreground_package)
                fg_act = str(args.foreground_activity)
                outside = (fg_pkg == args.home_package) or (
                    fg_pkg == args.target_app
                    and any(fg_act.endswith(suffix) for suffix in (args.outside_activity or []))
                )
                sharing = is_share_ui_visible(lines)
                exited = bool(lines) and not sharing and outside
                _emit(
                    Envelope.success(
                        "guard.verify-share-exit",
                        {
                            "exited": exited,
                            "outside_foreground": outside,
                            "share_ui_visible": sharing,
                        },
                    )
                )
                return 0 if exited else 1
            raise InvalidArgsError(f"Unknown guard subcommand: {args.guard_cmd}")
        except Exception as exc:
            _emit(Envelope.failure(f"guard.{args.guard_cmd}", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "trace-report":
        try:
            src_path = args.trace_path or args.file
            if src_path is None:
                raise InvalidArgsError("trace-report requires <trace_path> or --file <path>")
            res = compile_trace_report(
                src_path,
                journal_path=args.journal,
                screenshots_dir=args.screenshots_dir,
                out_path=args.out,
                title=args.title,
                embed_screenshots=not args.no_embed_screenshots,
                max_screenshot_width=args.max_screenshot_width,
                write_file=not args.summary_only,
            )
            _emit(Envelope.success("trace-report", res))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("trace-report", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "uitree-diff":
        try:
            if args.out_json is not None or args.out_html is not None:
                res = compile_uitree_audit_report(
                    before_xml=args.before_xml,
                    after_xml=args.after_xml,
                    bounds_shift_threshold_px=args.shift_limit_px,
                    title=args.title,
                    out_json_path=args.out_json,
                    out_html_path=args.out_html,
                )
            else:
                res = diff_android_uitree(
                    args.before_xml,
                    args.after_xml,
                    bounds_shift_threshold_px=args.shift_limit_px,
                )
            _emit(Envelope.success("uitree-diff", res))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("uitree-diff", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "lint-playbook":
        try:
            pb_source: Any
            if args.stdin:
                pb_source = sys.stdin.read()
            else:
                pb_source = args.playbook or args.file
            if pb_source is None:
                raise InvalidArgsError("lint-playbook requires <playbook.json>, --file, or --stdin")

            if (
                args.before_xml is not None
                or args.after_xml is not None
                or args.out_json is not None
                or args.out_html is not None
            ):
                if args.before_xml is not None and args.after_xml is not None:
                    res = compile_uitree_audit_report(
                        before_xml=args.before_xml,
                        after_xml=args.after_xml,
                        playbook=pb_source,
                        strict=bool(args.strict),
                        title=args.title,
                        out_json_path=args.out_json,
                        out_html_path=args.out_html,
                    )
                    passed = bool(res["report"]["playbook_lint"]["passed"])
                else:
                    lint_res = lint_automation_playbook(
                        pb_source,
                        after_xml=args.after_xml,
                        strict=bool(args.strict),
                    )
                    if args.out_json is not None or args.out_html is not None:
                        res = compile_uitree_audit_report(
                            playbook=pb_source,
                            strict=bool(args.strict),
                            title=args.title,
                            out_json_path=args.out_json,
                            out_html_path=args.out_html,
                        )
                        passed = bool(res["report"]["playbook_lint"]["passed"])
                    else:
                        res = lint_res
                        passed = bool(lint_res["passed"])
            else:
                res = lint_automation_playbook(pb_source, strict=bool(args.strict))
                passed = bool(res["passed"])

            _emit(Envelope.success("lint-playbook", res))
            return 0 if passed else 1
        except Exception as exc:
            _emit(Envelope.failure("lint-playbook", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "export-workflow":
        try:
            if args.file is not None:
                if not args.file.is_file():
                    raise InvalidArgsError(f"Trace file not found: {args.file}")
                raw_trace = args.file.read_text(encoding="utf-8")
            elif args.stdin:
                raw_trace = sys.stdin.read()
            else:
                raise InvalidArgsError("export-workflow requires --file or --stdin")
            res = export_workflow(
                raw_trace,
                output_format=args.format,
                name=args.name,
                stop_on_error=not args.continue_on_error,
                skip_failed=args.skip_failed,
                out_path=args.out,
            )
            if args.raw:
                sys.stdout.write(res["content"])
                if not res["content"].endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
            else:
                _emit(Envelope.success("export-workflow", res))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("export-workflow", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "diff-snapshot" and args.before is not None and args.after is not None:
        try:
            res = diff_snapshots(load_snapshot(args.before), load_snapshot(args.after))
            _emit(Envelope.success("diff-snapshot", res))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("diff-snapshot", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "assert-ui" and args.snapshot is not None:
        try:
            assertions = _parse_cli_assertions(args)
            res = evaluate_ui_assertions(load_snapshot(args.snapshot), assertions)
            _emit(Envelope.success("assert-ui", res))
            return 0 if res["passed"] else 1
        except Exception as exc:
            _emit(Envelope.failure("assert-ui", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "logcat-audit" and (args.file is not None or args.stdin):
        try:
            if args.file is not None:
                res = audit_logcat_file(
                    args.file,
                    package=args.package,
                    fail_on_strict_mode=not args.allow_strict_mode,
                )
            else:
                res = audit_logcat(
                    sys.stdin.read(),
                    package=args.package,
                    fail_on_strict_mode=not args.allow_strict_mode,
                )
            _emit(Envelope.success("logcat-audit", res))
            return 0 if res["passed"] else 1
        except Exception as exc:
            _emit(Envelope.failure("logcat-audit", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "learnings":
        try:
            if args.learn_cmd == "list":
                items = list_app_learnings()
                _emit(Envelope.success("learnings.list", {"count": len(items), "items": [i.to_dict() for i in items]}))
                return 0
            if args.learn_cmd == "show":
                item = load_app_learning(args.app_id)
                if item is None:
                    raise InvalidArgsError(f"No learning profile found for {args.app_id!r}")
                _emit(Envelope.success("learnings.show", item.to_dict()))
                return 0
            raw = args.file.read_text(encoding="utf-8") if args.file else (sys.stdin.read() if args.stdin else "")
            if not raw.strip():
                raise InvalidArgsError("learnings save requires --stdin or --file")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not parsed.get("app_id"):
                raise InvalidArgsError("AppLearning JSON must be an object containing 'app_id'")
            saved = save_app_learning(AppLearning.from_dict(parsed))
            _emit(Envelope.success("learnings.save", {"path": str(saved), "app_id": parsed["app_id"]}))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("learnings", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    if cmd == "mcp":
        server = MobileMcpServer(lock_dir=args.lock_dir, state_dir=args.state_dir)
        return server.serve_stdio()

    if cmd == "daemon":
        try:
            if args.daemon_cmd == "serve":
                d = MobileDaemon(
                    port=args.port,
                    idle_timeout_s=args.idle_timeout,
                    data_dir=args.data_dir,
                )
                return d.serve_forever()
            if args.daemon_cmd == "start":
                info = spawn_detached_daemon(
                    port=args.port,
                    idle_timeout_s=args.idle_timeout,
                    data_dir=args.data_dir,
                )
                _emit(Envelope.success("daemon.start", info))
                return 0
            if args.daemon_cmd == "stop":
                res = call_daemon("shutdown", data_dir=args.data_dir, timeout=5.0)
                if res is None:
                    _emit(Envelope.success("daemon.stop", {"stopping": False, "running": False}))
                    return 0
                print(json.dumps(res[0], ensure_ascii=False, indent=2))
                return res[1]
            res = call_daemon("health", data_dir=args.data_dir, timeout=3.0)
            if res is None:
                _emit(Envelope.success("daemon.status", {"running": False}))
                return 0
            print(json.dumps(res[0], ensure_ascii=False, indent=2))
            return res[1]
        except Exception as exc:
            _emit(Envelope.failure("daemon", exc))
            return 1

    if cmd == "lease":
        try:
            if args.manual:
                meta = set_manual_mode(
                    args.platform, args.device, owner=args.owner, task=args.task, lock_dir=args.lock_dir
                )
                _emit(Envelope.success("lease", {"mode": "manual", "lease": meta}))
                return 0
            if args.release:
                res = clear_manual_mode(args.platform, args.device, lock_dir=args.lock_dir)
                _emit(Envelope.success("lease", res))
                return 0
            if args.recover:
                res = recover_device(args.platform, args.device, lock_dir=args.lock_dir)
                _emit(Envelope.success("lease", res))
                return 0 if res.get("ok") else 1
            st = DeviceLease(args.platform, args.device, lock_dir=args.lock_dir).status()
            _emit(Envelope.success("lease", st))
            return 0
        except LeaseError as exc:
            _emit(Envelope.failure("lease", exc))
            return exc.exit_code

    if not getattr(args, "platform", None) or not getattr(args, "device", None):
        if cmd == "diff-snapshot":
            _emit(Envelope.failure(cmd, InvalidArgsError("diff-snapshot requires --before and --after, or --platform and --device")))
        elif cmd == "assert-ui":
            _emit(Envelope.failure(cmd, InvalidArgsError("assert-ui requires --snapshot or (--platform and --device)")))
        elif cmd == "logcat-audit":
            _emit(Envelope.failure(cmd, InvalidArgsError("logcat-audit requires --file, --stdin, or (--platform android --device <serial>)")))
        else:
            _emit(Envelope.failure(cmd, InvalidArgsError(f"{cmd} requires --platform and --device")))
        return 1

    forwarded = _try_forward_to_daemon(cmd, args)
    if forwarded is not None:
        return forwarded

    state_path = args.state or default_state_path(args.platform, args.device)
    try:
        tracker = load_tracker(state_path, args.platform, args.device)
        adapter = make_adapter(
            args.platform,
            args.device,
            driver=args.driver,
            wda_port=args.wda_port,
            wda_bundle_id=args.wda_bundle_id,
            signing_expires_at=args.signing_expires_at,
            tracker=tracker,
            lock_dir=args.lock_dir,
            verify_before_tap=not args.no_pre_tap_verify,
        )
    except Exception as exc:
        _emit(Envelope.failure(cmd, exc))
        return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    # Read-only commands
    if cmd == "doctor":
        try:
            hc = adapter.health_check()
            lease_st = DeviceLease(args.platform, args.device, lock_dir=args.lock_dir).status()
            _emit(
                Envelope.success(
                    "doctor",
                    {
                        "platform": args.platform,
                        "device_id": args.device,
                        "health": hc,
                        "capabilities": adapter.get_capabilities(),
                        "lease": lease_st,
                    },
                )
            )
            return 0 if hc.get("ok") else 1
        except Exception as exc:
            _emit(Envelope.failure("doctor", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "observe":
        try:
            adapter.connect()
            snap, rendered = adapter.observe(mode=args.mode, interactive_only=args.interactive)
            save_tracker(state_path, adapter.tracker)
            if args.raw:
                print(rendered)
            else:
                obs_payload: dict[str, Any] = {
                    "snapshot_id": snap.snapshot_id,
                    "generation": snap.generation,
                    "lease_epoch": snap.lease_epoch,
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
                _emit(Envelope.success("observe", obs_payload))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("observe", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "find":
        try:
            adapter.connect()
            if args.locator and is_semantic_locator(args.locator):
                snap, matches = adapter.find_locator(args.locator, refresh=not args.no_refresh)
            else:
                if not args.no_refresh or adapter.tracker.latest is None:
                    snap, _ = adapter.observe(mode="full")
                else:
                    snap = adapter.tracker.latest
                matches = snap.find(
                    text=args.text or args.locator,
                    exact=args.exact,
                    role=args.role,
                    resource_id=args.resource_id,
                    interactive_only=args.interactive,
                )
            save_tracker(state_path, adapter.tracker)
            _emit(
                Envelope.success(
                    "find",
                    {
                        "snapshot_id": snap.snapshot_id,
                        "count": len(matches),
                        "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                    },
                )
            )
            return 0
        except Exception as exc:
            _emit(Envelope.failure("find", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "wait":
        try:
            adapter.connect()
            snap, matches = adapter.wait_for(
                text=args.text,
                exact=args.exact,
                role=args.role,
                resource_id=args.resource_id,
                app=args.app,
                gone=args.gone,
                timeout_s=args.timeout,
                interval_s=args.interval,
            )
            save_tracker(state_path, adapter.tracker)
            _emit(
                Envelope.success(
                    "wait",
                    {
                        "snapshot_id": snap.snapshot_id,
                        "foreground_app": snap.foreground_app,
                        "matched": len(matches),
                        "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                    },
                )
            )
            return 0
        except Exception as exc:
            _emit(Envelope.failure("wait", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "wait-stable":
        try:
            adapter.connect()
            parsed_assertions: list[dict[str, Any]] | None = None
            if args.assertions is not None:
                raw_a = json.loads(args.assertions)
                if not isinstance(raw_a, list):
                    raise InvalidArgsError("--assertions must decode to a JSON array")
                parsed_assertions = raw_a
            has_pred = parsed_assertions is not None or any((args.text, args.role, args.resource_id))
            if has_pred:
                res = adapter.wait_until(
                    assertions=parsed_assertions,
                    text=args.text,
                    exact=args.exact,
                    role=args.role,
                    resource_id=args.resource_id,
                    app=args.app,
                    gone=args.gone,
                    settle_ms=args.stable_ms,
                    min_stable_samples=args.min_samples,
                    timeout_s=args.timeout,
                    interval_s=args.interval,
                    check_frame=args.check_frame,
                    frame_threshold=args.frame_threshold,
                    ignore_bounds_jitter_px=args.jitter_px,
                    expected_app=args.app,
                    abort_on_crash=args.abort_on_crash,
                    crash_package=args.crash_package,
                )
            else:
                res = adapter.wait_stable(
                    stable_ms=args.stable_ms,
                    min_stable_samples=args.min_samples,
                    timeout_s=args.timeout,
                    interval_s=args.interval,
                    check_frame=args.check_frame,
                    frame_threshold=args.frame_threshold,
                    ignore_bounds_jitter_px=args.jitter_px,
                    expected_app=args.app,
                    abort_on_crash=args.abort_on_crash,
                    crash_package=args.crash_package,
                )
            save_tracker(state_path, adapter.tracker)
            _emit(Envelope.success("wait-stable", res.to_dict()))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("wait-stable", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "screenshot":
        try:
            adapter.connect()
            marks: list[dict[str, object]] | None = None
            snap_id: str | None = None
            if args.som:
                snap, data, marks = adapter.screenshot_som(
                    interactive_only=not args.all_elements,
                    max_width=args.max_width,
                    image_format=args.format,
                )
                snap_id = snap.snapshot_id
                save_tracker(state_path, adapter.tracker)
            else:
                raw = adapter.screenshot()
                data = (
                    compress_screenshot(raw, max_width=args.max_width, image_format=args.format)
                    if (args.max_width or args.format != "PNG")
                    else raw
                )
            out_path = args.out
            if out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(data)
            payload: dict[str, Any] = {
                "bytes": len(data),
                "format": args.format,
                "sha256": hashlib.sha256(data).hexdigest(),
                "path": str(out_path) if out_path is not None else None,
                "som": bool(args.som),
            }
            if snap_id is not None:
                payload["snapshot_id"] = snap_id
                payload["marks"] = marks
            _emit(Envelope.success("screenshot", payload))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("screenshot", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "apps":
        try:
            adapter.connect()
            apps = adapter.list_apps()
            _emit(Envelope.success("apps", {"count": len(apps), "apps": apps}))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("apps", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "diff-snapshot":
        try:
            adapter.connect()
            if args.before is None:
                prev = adapter.tracker.previous
                curr = adapter.tracker.latest
                if curr is None:
                    raise InvalidArgsError("diff-snapshot requires --before or an active snapshot in --state")
                if prev is None:
                    prev = curr
                    curr, _ = adapter.observe(mode="compact")
                    save_tracker(state_path, adapter.tracker)
                res = diff_snapshots(prev, curr)
            else:
                before_snap = load_snapshot(args.before)
                after_snap, _ = adapter.observe(mode="compact")
                save_tracker(state_path, adapter.tracker)
                res = diff_snapshots(before_snap, after_snap)
            _emit(Envelope.success("diff-snapshot", res))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("diff-snapshot", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "assert-ui":
        try:
            assertions = _parse_cli_assertions(args)
            adapter.connect()
            if not args.no_refresh or adapter.tracker.latest is None:
                snap, _ = adapter.observe(mode="compact")
                save_tracker(state_path, adapter.tracker)
            else:
                snap = adapter.tracker.latest
            res = evaluate_ui_assertions(snap, assertions)
            _emit(Envelope.success("assert-ui", res))
            return 0 if res["passed"] else 1
        except Exception as exc:
            _emit(Envelope.failure("assert-ui", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    if cmd == "logcat-audit":
        try:
            if args.platform != "android":
                raise UnsupportedActionError("logcat-audit is only supported on Android devices")
            adapter.connect()
            log_raw = adapter.dump_logcat(lines=args.lines, clear=args.clear)
            res = audit_logcat(
                log_raw,
                package=args.package,
                fail_on_strict_mode=not args.allow_strict_mode,
            )
            _emit(Envelope.success("logcat-audit", res))
            return 0 if res["passed"] else 1
        except Exception as exc:
            _emit(Envelope.failure("logcat-audit", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1
        finally:
            adapter.close()

    # Load batch steps before lease acquisition so read-only batches skip write lock
    batch_steps: list[dict[str, Any]] | None = None
    needs_lease = True
    if cmd == "batch":
        try:
            if args.file is not None:
                raw_batch = args.file.read_text(encoding="utf-8")
            elif args.stdin:
                raw_batch = sys.stdin.read()
            else:
                raise InvalidArgsError("batch requires --stdin or --file")
            parsed = json.loads(raw_batch)
            if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
                batch_steps = parsed["steps"]
            elif isinstance(parsed, list):
                batch_steps = parsed
            else:
                raise InvalidArgsError("batch input must be a JSON array or {'steps': [...]}")
            needs_lease = batch_requires_write(batch_steps)
        except Exception as exc:
            _emit(Envelope.failure("batch", exc))
            return exc.exit_code if isinstance(exc, MobileAutoError) else 1

    lease: DeviceLease | None = None
    if needs_lease:
        try:
            lease = ensure_write_allowed(
                args.platform, args.device, task=f"cli:{cmd}", lock_dir=args.lock_dir
            )
        except LeaseError as exc:
            _emit(Envelope.failure(cmd, exc))
            return exc.exit_code

    try:
        adapter.connect()
        if cmd == "batch":
            assert batch_steps is not None
            res_dict = execute_batch(
                adapter,
                batch_steps,
                stop_on_error=not args.continue_on_error,
                receipt=bool(args.receipt),
                attempt_id=args.attempt_id,
            )
            save_tracker(state_path, adapter.tracker)
            env = Envelope.success("batch", res_dict)
            print(json.dumps(env.to_dict(), ensure_ascii=False, indent=None if args.receipt else 2))
            return 0 if res_dict.get("ok") else 1

        if cmd == "exec":
            if args.file is not None:
                snippet = args.file.read_text(encoding="utf-8")
            elif args.stdin:
                snippet = sys.stdin.read()
            elif args.code:
                snippet = args.code
            else:
                raise InvalidArgsError("exec requires --code, --file, or --stdin")
            res_dict = run_code(adapter, snippet)
            save_tracker(state_path, adapter.tracker)
            _emit(Envelope.success("exec", res_dict))
            return 0 if res_dict.get("ok") else 1

        if cmd == "tap":
            before_png = adapter.screenshot() if args.verify_frame_change else None
            raw_ref = args.ref or args.target
            if raw_ref and is_semantic_locator(raw_ref):
                res = adapter.tap_locator(raw_ref, refresh=True)
            elif raw_ref:
                snap_id, ref_id = parse_scoped_ref(raw_ref, args.snapshot_id)
                res = adapter.tap(ref_id, snap_id)
            elif args.rx is not None and args.ry is not None:
                res = adapter.tap_rel(args.rx, args.ry, args.snapshot_id)
            elif args.x is not None and args.y is not None:
                if not args.snapshot_id:
                    raise InvalidArgsError("tap --x --y requires --snapshot-id")
                res = adapter.tap_xy(args.x, args.y, args.snapshot_id)
            else:
                raise InvalidArgsError("tap requires a semantic locator, scoped ref, (--rx,--ry), or (--x,--y,--snapshot-id)")
            if before_png is not None:
                res.detail["frame_diff"] = adapter.verify_frame_change(before_png)
        elif cmd == "long-press":
            raw_ref = args.ref or args.target
            if not raw_ref:
                raise InvalidArgsError("long-press requires a semantic locator or scoped ref")
            if is_semantic_locator(raw_ref):
                res = adapter.long_press_locator(raw_ref, duration_ms=args.duration_ms, refresh=True)
            else:
                snap_id, ref_id = parse_scoped_ref(raw_ref, args.snapshot_id)
                res = adapter.long_press(ref_id, snap_id, duration_ms=args.duration_ms)
        elif cmd == "swipe":
            if all(getattr(args, k, None) is not None for k in ("x1", "y1", "x2", "y2")):
                res = adapter.swipe_xy(args.x1, args.y1, args.x2, args.y2, duration_ms=args.duration_ms)
            elif args.direction:
                res = adapter.swipe(args.direction, distance=args.distance, duration_ms=args.duration_ms)
            else:
                raise InvalidArgsError("swipe requires --direction or (--x1 --y1 --x2 --y2)")
        elif cmd == "type":
            text_val = sys.stdin.read() if args.stdin else args.text
            if text_val is None:
                raise InvalidArgsError("type requires --text or --stdin")
            res = adapter.type_text(text_val, clear=args.clear)
        elif cmd == "press-key":
            res = adapter.press_key(args.key)
        elif cmd == "launch":
            res = adapter.launch_app(args.app)
        elif cmd == "stop":
            res = adapter.stop_app(args.app)
        elif cmd == "open-url":
            res = adapter.open_url(args.url, app_id=args.app)
        elif cmd == "home":
            res = adapter.home()
        elif cmd == "back":
            res = adapter.back()
        else:
            raise InvalidArgsError(f"Unhandled command: {cmd}")

        save_tracker(state_path, adapter.tracker)
        _emit(Envelope.success(cmd, res.to_dict()))
        return 0 if res.ok else 1
    except Exception as exc:
        _emit(Envelope.failure(cmd, exc))
        return exc.exit_code if isinstance(exc, MobileAutoError) else 1
    finally:
        try:
            adapter.close()
        finally:
            if lease is not None:
                lease.release()


if __name__ == "__main__":
    raise SystemExit(main())
