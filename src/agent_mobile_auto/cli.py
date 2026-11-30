"""Canonical JSON-envelope CLI entrypoint for agent-mobile-auto."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from agent_mobile_auto import __version__
from agent_mobile_auto.daemon import (
    DEFAULT_IDLE_TIMEOUT_S,
    MobileDaemon,
    call_daemon,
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
from agent_mobile_auto.errors import InvalidArgsError, LeaseError, MobileAutoError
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
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.paths import default_state_path
from agent_mobile_auto.protocol import Envelope, parse_scoped_ref
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.som import compress_screenshot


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


def _add_device_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--platform", required=True, choices=["android", "ios"])
    p.add_argument("--device", required=True, help="Explicit Android ADB serial or iOS UDID")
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
    wifi_sub.add_parser("mdns", help="Discover Android wireless debugging endpoints on local LAN via mDNS")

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

    p_swipe = sub.add_parser("swipe", help="Swipe screen in a direction")
    _add_device_args(p_swipe)
    p_swipe.add_argument("--direction", required=True, choices=["up", "down", "left", "right"])
    p_swipe.add_argument("--distance", type=float, default=0.5)
    p_swipe.add_argument("--duration-ms", type=int, default=300)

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

    return parser


def _try_forward_to_daemon(cmd: str, args: argparse.Namespace) -> int | None:
    """Transparently reuse a running loopback daemon when using default state/lock paths."""
    if getattr(args, "no_daemon", False):
        return None
    if getattr(args, "lock_dir", None) is not None or getattr(args, "state", None) is not None:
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
        params.update({"direction": args.direction, "distance": args.distance, "duration_ms": args.duration_ms})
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
        raw_batch = args.file.read_text(encoding="utf-8") if args.file else (sys.stdin.read() if args.stdin else "")
        if not raw_batch.strip():
            return None
        parsed = json.loads(raw_batch)
        steps = parsed["steps"] if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list) else parsed
        params.update({"steps": steps, "stop_on_error": not args.continue_on_error})
    elif cmd == "exec":
        snippet = args.file.read_text(encoding="utf-8") if args.file else (sys.stdin.read() if args.stdin else args.code)
        if not snippet:
            return None
        params.update({"code": snippet})

    res = call_daemon(cmd, params, timeout=120.0)
    if res is None:
        return None
    env_dict, exit_code = res
    if cmd == "observe" and getattr(args, "raw", False) and env_dict.get("ok"):
        print(env_dict["data"]["rendered"])
    else:
        print(json.dumps(env_dict, ensure_ascii=False, indent=2))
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
            services = adb_mdns_services()
            _emit(Envelope.success("wifi.mdns", {"count": len(services), "services": services}))
            return 0
        except Exception as exc:
            _emit(Envelope.failure("wifi", exc))
            return 1

    if cmd == "skill":
        print(_load_builtin_skill())
        return 0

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
                _emit(
                    Envelope.success(
                        "observe",
                        {
                            "snapshot_id": snap.snapshot_id,
                            "generation": snap.generation,
                            "lease_epoch": snap.lease_epoch,
                            "foreground_app": snap.foreground_app,
                            "orientation": snap.orientation,
                            "screen_size": list(snap.screen_size),
                            "element_count": len(snap.elements),
                            "rendered": rendered,
                        },
                    )
                )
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
                snap, matches = adapter.find(
                    text=args.text or args.locator,
                    exact=args.exact,
                    role=args.role,
                    resource_id=args.resource_id,
                    interactive_only=args.interactive,
                    refresh=not args.no_refresh,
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
            res_dict = execute_batch(adapter, batch_steps, stop_on_error=not args.continue_on_error)
            save_tracker(state_path, adapter.tracker)
            _emit(Envelope.success("batch", res_dict))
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
            res = adapter.swipe(args.direction, distance=args.distance, duration_ms=args.duration_ms)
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
