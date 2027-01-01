"""Loopback-only hot-connection SessionPool and auto-idle local Daemon.

Eliminates per-command Python/uiautomator2/WDA cold starts while keeping zero negative side
effects: strictly binds 127.0.0.1 with per-instance Bearer token, auto-exits when idle,
preserves all DeviceLease/manual-takeover invariants, and shares warm adapters with MCP.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from agent_mobile_auto import __version__
from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions, load_snapshot
from agent_mobile_auto.engine import (
    batch_requires_write,
    execute_batch,
    list_all_devices,
    load_tracker,
    make_adapter,
    save_tracker,
)
from agent_mobile_auto.errors import ErrorCode, InvalidArgsError, MobileAutoError
from agent_mobile_auto.lease import (
    DeviceLease,
    clear_manual_mode,
    ensure_write_allowed,
    pid_exists,
    recover_device,
    set_manual_mode,
)
from agent_mobile_auto.locators import is_semantic_locator
from agent_mobile_auto.logcat_audit import audit_logcat
from agent_mobile_auto.paths import default_data_dir, default_state_path
from agent_mobile_auto.protocol import Envelope, parse_scoped_ref
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.som import compress_screenshot

DEFAULT_IDLE_TIMEOUT_S = 900.0  # 15 minutes


def daemon_info_path(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    return base / "daemon.json"


def read_daemon_info(data_dir: Path | str | None = None) -> dict[str, Any] | None:
    path = daemon_info_path(data_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        pid = int(data.get("pid") or 0)
        if pid <= 0 or not pid_exists(pid):
            return None
        return data
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_daemon_info(info: dict[str, Any], data_dir: Path | str | None = None) -> Path:
    path = daemon_info_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def _clear_daemon_info(expected_pid: int | None = None, data_dir: Path | str | None = None) -> None:
    path = daemon_info_path(data_dir)
    if not path.exists():
        return
    if expected_pid is not None:
        try:
            cur = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cur, dict) and int(cur.get("pid") or 0) != expected_pid:
                return
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    path.unlink(missing_ok=True)


class SessionPool:
    """Thread-safe in-process pool of warm device adapters (shared by Daemon & MCP)."""

    def __init__(
        self,
        *,
        lock_dir: Path | str | None = None,
        state_dir: Path | str | None = None,
        adapter_factory: Any = None,
    ) -> None:
        self.lock_dir = lock_dir
        self.state_dir = state_dir
        self._adapter_factory = adapter_factory or make_adapter
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str, int], tuple[Any, Path]] = {}

    def get(
        self,
        platform: str,
        device_id: str,
        *,
        driver: str = "u2",
        wda_port: int = 8100,
        wda_bundle_id: str | None = None,
        signing_expires_at: str | None = None,
        state_path: Path | None = None,
        verify_before_tap: bool = True,
    ) -> tuple[Any, Path]:
        plat = platform.strip().lower()
        dev = device_id.strip()
        key = (plat, dev, driver, int(wda_port))
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                adapter, sp = cached
                adapter.verify_before_tap = verify_before_tap
                return adapter, sp

            sp = state_path or default_state_path(plat, dev, state_dir=self.state_dir)
            tracker = load_tracker(sp, plat, dev)
            adapter = self._adapter_factory(
                plat,
                dev,
                driver=driver,
                wda_port=wda_port,
                wda_bundle_id=wda_bundle_id,
                signing_expires_at=signing_expires_at,
                tracker=tracker,
                lock_dir=self.lock_dir,
                state_dir=self.state_dir,
                verify_before_tap=verify_before_tap,
            )
            self._entries[key] = (adapter, sp)
            return adapter, sp

    def drop(self, platform: str, device_id: str) -> None:
        plat = platform.strip().lower()
        dev = device_id.strip()
        with self._lock:
            to_remove = [k for k in self._entries if k[0] == plat and k[1] == dev]
            for k in to_remove:
                adapter, _ = self._entries.pop(k)
                try:
                    adapter.close()
                except Exception:
                    pass

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for adapter, _ in entries:
            try:
                adapter.close()
            except Exception:
                pass

    def active_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"platform": k[0], "device_id": k[1], "driver": k[2], "wda_port": k[3]}
                for k in sorted(self._entries)
            ]


def _call_tap_with_verify(fn: Any, *args: Any, adapter: Any, verify: bool | None) -> Any:
    if verify is None:
        return fn(*args)
    try:
        return fn(*args, verify=verify)
    except TypeError:
        orig_v = adapter.verify_before_tap
        adapter.verify_before_tap = verify
        try:
            return fn(*args)
        finally:
            adapter.verify_before_tap = orig_v


class MobileDaemon:
    """Loopback HTTP JSON daemon keeping warm device connections across CLI calls."""

    def __init__(
        self,
        *,
        port: int = 0,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
        data_dir: Path | str | None = None,
        lock_dir: Path | str | None = None,
        state_dir: Path | str | None = None,
        adapter_factory: Any = None,
    ) -> None:
        self.host = "127.0.0.1"
        self.requested_port = int(port)
        self.idle_timeout_s = float(idle_timeout_s)
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.lock_dir = lock_dir
        self.state_dir = state_dir
        self.token = secrets.token_urlsafe(24)
        self.pool = SessionPool(
            lock_dir=lock_dir,
            state_dir=state_dir,
            adapter_factory=adapter_factory,
        )
        self._last_activity = time.monotonic()
        self._stop_event = threading.Event()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.bound_port: int = 0
        self.started_at: float = 0.0

    def _touch(self) -> None:
        self._last_activity = time.monotonic()

    def _dispatch_rpc(self, command: str, params: dict[str, Any]) -> tuple[Envelope, int]:
        self._touch()
        try:
            if command == "health":
                return (
                    Envelope.success(
                        "daemon.status",
                        {
                            "running": True,
                            "pid": os.getpid(),
                            "version": __version__,
                            "port": self.bound_port,
                            "uptime_s": round(time.monotonic() - self.started_at, 1),
                            "idle_s": round(time.monotonic() - self._last_activity, 1),
                            "batch_receipt": True,
                            "sessions": self.pool.active_sessions(),
                        },
                    ),
                    0,
                )

            if command == "shutdown":
                threading.Thread(target=self.stop, daemon=True).start()
                return Envelope.success("daemon.stop", {"stopping": True, "pid": os.getpid()}), 0

            if command == "devices":
                return Envelope.success("devices", list_all_devices()), 0

            if command == "lease":
                plat = str(params["platform"])
                dev = str(params["device"])
                act = str(params.get("action", "status")).lower()
                if act == "manual":
                    meta = set_manual_mode(
                        plat,
                        dev,
                        owner=str(params.get("owner", "human")),
                        task=str(params.get("task", "manual-takeover")),
                        lock_dir=self.lock_dir,
                    )
                    return Envelope.success("lease", {"mode": "manual", "lease": meta}), 0
                if act == "release":
                    return Envelope.success("lease", clear_manual_mode(plat, dev, lock_dir=self.lock_dir)), 0
                if act == "recover":
                    self.pool.drop(plat, dev)
                    res = recover_device(plat, dev, lock_dir=self.lock_dir)
                    return Envelope.success("lease", res), (0 if res.get("ok") else 1)
                return Envelope.success("lease", DeviceLease(plat, dev, lock_dir=self.lock_dir).status()), 0

            plat = str(params["platform"])
            dev = str(params["device"])
            adapter, state_path = self.pool.get(
                plat,
                dev,
                driver=str(params.get("driver", "u2")),
                wda_port=int(params.get("wda_port", 8100)),
                wda_bundle_id=params.get("wda_bundle_id"),
                signing_expires_at=params.get("signing_expires_at"),
                state_path=Path(params["state"]) if params.get("state") else None,
                verify_before_tap=bool(params.get("verify_before_tap", True)),
            )

            # Read-only commands
            if command == "doctor":
                hc = adapter.health_check()
                lease_st = DeviceLease(plat, dev, lock_dir=self.lock_dir).status()
                return (
                    Envelope.success(
                        "doctor",
                        {
                            "platform": plat,
                            "device_id": dev,
                            "health": hc,
                            "capabilities": adapter.get_capabilities(),
                            "lease": lease_st,
                            "via_daemon": True,
                        },
                    ),
                    0 if hc.get("ok") else 1,
                )

            if command == "observe":
                snap, rendered = adapter.observe(
                    mode=params.get("mode", "compact"),
                    interactive_only=bool(params.get("interactive_only", False)),
                )
                save_tracker(state_path, adapter.tracker)
                obs_data: dict[str, Any] = {
                    "snapshot_id": snap.snapshot_id,
                    "generation": snap.generation,
                    "lease_epoch": snap.lease_epoch,
                    "foreground_app": snap.foreground_app,
                    "orientation": snap.orientation,
                    "screen_size": list(snap.screen_size),
                    "element_count": len(snap.elements),
                    "rendered": rendered,
                    "via_daemon": True,
                }
                if getattr(adapter, "last_observe_degraded", False):
                    obs_data["degraded"] = True
                    obs_data["degraded_reason"] = str(
                        getattr(adapter, "last_observe_degraded_reason", "")
                    )
                return (
                    Envelope.success("observe", obs_data),
                    0,
                )

            if command == "find":
                if params.get("locator") and is_semantic_locator(str(params["locator"])):
                    snap, matches = adapter.find_locator(
                        str(params["locator"]),
                        refresh=bool(params.get("refresh", True)),
                    )
                else:
                    if bool(params.get("refresh", True)) or adapter.tracker.latest is None:
                        snap, _ = adapter.observe(mode="full")
                    else:
                        snap = adapter.tracker.latest
                    matches = snap.find(
                        text=params.get("text"),
                        exact=bool(params.get("exact", False)),
                        role=params.get("role"),
                        resource_id=params.get("resource_id"),
                        interactive_only=bool(params.get("interactive_only", False)),
                    )
                save_tracker(state_path, adapter.tracker)
                return (
                    Envelope.success(
                        "find",
                        {
                            "snapshot_id": snap.snapshot_id,
                            "count": len(matches),
                            "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                            "via_daemon": True,
                        },
                    ),
                    0,
                )

            if command == "wait":
                snap, matches = adapter.wait_for(
                    text=params.get("text"),
                    exact=bool(params.get("exact", False)),
                    role=params.get("role"),
                    resource_id=params.get("resource_id"),
                    app=params.get("app"),
                    gone=bool(params.get("gone", False)),
                    timeout_s=float(params.get("timeout_s", 10.0)),
                    interval_s=float(params.get("interval_s", 0.4)),
                )
                save_tracker(state_path, adapter.tracker)
                return (
                    Envelope.success(
                        "wait",
                        {
                            "snapshot_id": snap.snapshot_id,
                            "foreground_app": snap.foreground_app,
                            "matched": len(matches),
                            "matches": [m.to_dict(snap.snapshot_id) for m in matches],
                            "via_daemon": True,
                        },
                    ),
                    0,
                )

            if command == "screenshot":
                fmt = str(params.get("format", "PNG")).upper()
                max_w = params.get("max_width")
                marks: list[dict[str, object]] | None = None
                snap_id: str | None = None
                if bool(params.get("som", False)):
                    snap, data, marks = adapter.screenshot_som(
                        interactive_only=bool(params.get("interactive_only", True)),
                        max_width=int(max_w) if max_w else None,
                        image_format=fmt,
                    )
                    snap_id = snap.snapshot_id
                    save_tracker(state_path, adapter.tracker)
                else:
                    raw = adapter.screenshot()
                    data = (
                        compress_screenshot(raw, max_width=int(max_w) if max_w else None, image_format=fmt)
                        if (max_w or fmt != "PNG")
                        else raw
                    )
                out_path = Path(params["out"]) if params.get("out") else None
                if out_path is not None:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(data)
                payload: dict[str, Any] = {
                    "bytes": len(data),
                    "format": fmt,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "path": str(out_path) if out_path is not None else None,
                    "som": bool(params.get("som", False)),
                    "via_daemon": True,
                }
                if bool(params.get("include_b64", False)):
                    payload["b64"] = base64.b64encode(data).decode("ascii")
                if snap_id is not None:
                    payload["snapshot_id"] = snap_id
                    payload["marks"] = marks
                return Envelope.success("screenshot", payload), 0

            if command == "apps":
                apps = adapter.list_apps()
                return Envelope.success("apps", {"count": len(apps), "apps": apps, "via_daemon": True}), 0

            if command == "assert-ui":
                assertions = params.get("assertions")
                if not isinstance(assertions, list) or not assertions:
                    raise InvalidArgsError("assert-ui requires a non-empty 'assertions' list")
                if bool(params.get("refresh", True)) or adapter.tracker.latest is None:
                    snap, _ = adapter.observe(mode="compact")
                    save_tracker(state_path, adapter.tracker)
                else:
                    snap = adapter.tracker.latest
                res_dict = evaluate_ui_assertions(snap, assertions)
                res_dict["via_daemon"] = True
                return Envelope.success("assert-ui", res_dict), (0 if res_dict["passed"] else 1)

            if command == "diff-snapshot":
                raw_before = params.get("before")
                raw_after = params.get("after")
                if raw_before is None:
                    prev = adapter.tracker.previous
                    curr = adapter.tracker.latest
                    if curr is None:
                        raise InvalidArgsError("diff-snapshot requires 'before' or an active snapshot")
                    if prev is None:
                        prev = curr
                        curr, _ = adapter.observe(mode="compact")
                        save_tracker(state_path, adapter.tracker)
                    before_snap, after_snap = prev, curr
                else:
                    before_snap = load_snapshot(raw_before)
                    if raw_after is not None:
                        after_snap = load_snapshot(raw_after)
                    else:
                        after_snap, _ = adapter.observe(mode="compact")
                        save_tracker(state_path, adapter.tracker)
                diff_res = diff_snapshots(before_snap, after_snap)
                diff_res["via_daemon"] = True
                return Envelope.success("diff-snapshot", diff_res), 0

            if command == "logcat-audit":
                log_raw = adapter.dump_logcat(
                    lines=int(params.get("lines", 1000)),
                    clear=bool(params.get("clear", False)),
                )
                audit_res = audit_logcat(log_raw, package=params.get("package"))
                audit_res["via_daemon"] = True
                return Envelope.success("logcat-audit", audit_res), (0 if audit_res["passed"] else 1)

            # Mutating commands acquire exclusive DeviceLease
            needs_lease = True
            if command == "batch":
                steps = params.get("steps") or []
                needs_lease = batch_requires_write(steps)

            lease = (
                ensure_write_allowed(plat, dev, task=f"daemon:{command}", lock_dir=self.lock_dir)
                if needs_lease
                else None
            )
            try:
                if command == "batch":
                    res_dict = execute_batch(
                        adapter,
                        params["steps"],
                        stop_on_error=bool(params.get("stop_on_error", True)),
                        receipt=bool(params.get("receipt", False)),
                        attempt_id=params.get("attempt_id"),
                    )
                    res_dict["via_daemon"] = True
                    save_tracker(state_path, adapter.tracker)
                    return Envelope.success("batch", res_dict), (0 if res_dict.get("ok") else 1)

                if command == "exec":
                    res_dict = run_code(adapter, str(params["code"]))
                    res_dict["via_daemon"] = True
                    save_tracker(state_path, adapter.tracker)
                    return Envelope.success("exec", res_dict), (0 if res_dict.get("ok") else 1)

                if command == "tap":
                    before_png = adapter.screenshot() if bool(params.get("verify_frame_change", False)) else None
                    raw_ref = params.get("ref") or params.get("target")
                    verify_opt = bool(params["verify_before_tap"]) if "verify_before_tap" in params else None
                    if raw_ref and is_semantic_locator(str(raw_ref)):
                        orig_v = adapter.verify_before_tap
                        if verify_opt is not None:
                            adapter.verify_before_tap = verify_opt
                        try:
                            res = adapter.tap_locator(str(raw_ref), refresh=True)
                        finally:
                            adapter.verify_before_tap = orig_v
                    elif raw_ref:
                        sid, rid = parse_scoped_ref(str(raw_ref), params.get("snapshot_id"))
                        res = _call_tap_with_verify(
                            adapter.tap, rid, sid, adapter=adapter, verify=verify_opt
                        )
                    elif params.get("rx") is not None and params.get("ry") is not None:
                        res = _call_tap_with_verify(
                            adapter.tap_rel,
                            float(params["rx"]),
                            float(params["ry"]),
                            params.get("snapshot_id"),
                            adapter=adapter,
                            verify=verify_opt,
                        )
                    elif params.get("x") is not None and params.get("y") is not None and params.get("snapshot_id"):
                        res = _call_tap_with_verify(
                            adapter.tap_xy,
                            int(params["x"]),
                            int(params["y"]),
                            str(params["snapshot_id"]),
                            adapter=adapter,
                            verify=verify_opt,
                        )
                    else:
                        raise InvalidArgsError("tap requires locator, ref, (rx,ry), or (x,y,snapshot_id)")
                    if before_png is not None:
                        res.detail["frame_diff"] = adapter.verify_frame_change(before_png)
                elif command == "long-press":
                    raw_ref = str(params.get("ref") or params.get("target") or "")
                    if is_semantic_locator(raw_ref):
                        res = adapter.long_press_locator(
                            raw_ref,
                            duration_ms=int(params.get("duration_ms", 800)),
                            refresh=True,
                        )
                    else:
                        sid, rid = parse_scoped_ref(raw_ref, params.get("snapshot_id"))
                        res = adapter.long_press(rid, sid, duration_ms=int(params.get("duration_ms", 800)))
                elif command in {"swipe", "swipe_xy"}:
                    if all(params.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
                        res = adapter.swipe_xy(
                            int(params["x1"]),
                            int(params["y1"]),
                            int(params["x2"]),
                            int(params["y2"]),
                            duration_ms=int(params.get("duration_ms", 300)),
                        )
                    else:
                        res = adapter.swipe(
                            params["direction"],
                            distance=float(params.get("distance", 0.5)),
                            duration_ms=int(params.get("duration_ms", 300)),
                        )
                elif command == "type":
                    res = adapter.type_text(str(params["text"]), clear=bool(params.get("clear", False)))
                elif command == "press-key":
                    res = adapter.press_key(str(params["key"]))
                elif command == "launch":
                    res = adapter.launch_app(str(params["app"]))
                elif command == "stop":
                    res = adapter.stop_app(str(params["app"]))
                elif command == "open-url":
                    res = adapter.open_url(str(params["url"]), app_id=params.get("app"))
                elif command == "home":
                    res = adapter.home()
                elif command == "back":
                    res = adapter.back()
                else:
                    raise InvalidArgsError(f"Unsupported daemon command: {command!r}")

                save_tracker(state_path, adapter.tracker)
                d = res.to_dict()
                d["via_daemon"] = True
                return Envelope.success(command, d), (0 if res.ok else 1)
            finally:
                if lease is not None:
                    lease.release()
        except Exception as exc:
            code = exc.exit_code if isinstance(exc, MobileAutoError) else 1
            return Envelope.failure(command, exc), code

    def _make_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        daemon = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return None

            def do_POST(self) -> None:  # noqa: N802
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {daemon.token}":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
                    return

                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    req = json.loads(raw.decode("utf-8"))
                    cmd = str(req.get("command") or "")
                    params = req.get("params") or {}
                    env, exit_code = daemon._dispatch_rpc(cmd, params if isinstance(params, dict) else {})
                    body = json.dumps({"envelope": env.to_dict(), "exit_code": exit_code}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                except Exception as exc:
                    body = json.dumps(
                        {"envelope": Envelope.failure("daemon", exc).to_dict(), "exit_code": 1},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def start_background(self) -> dict[str, Any]:
        """Start daemon HTTP server in a background thread and write ``daemon.json``."""
        server = http.server.ThreadingHTTPServer((self.host, self.requested_port), self._make_handler())
        server.daemon_threads = True
        self._server = server
        self.bound_port = int(server.server_address[1])
        self.started_at = time.monotonic()
        self._last_activity = self.started_at
        self._stop_event.clear()

        info = {
            "host": self.host,
            "port": self.bound_port,
            "pid": os.getpid(),
            "token": self.token,
            "version": __version__,
            "idle_timeout_s": self.idle_timeout_s,
            "batch_receipt": True,
        }
        _write_daemon_info(info, self.data_dir)

        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._thread.start()

        if self.idle_timeout_s > 0:
            threading.Thread(target=self._idle_watchdog, daemon=True).start()
        return info

    def serve_forever(self) -> int:
        self.start_background()
        try:
            while not self._stop_event.wait(0.3):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return 0

    def _idle_watchdog(self) -> None:
        while not self._stop_event.wait(5.0):
            if (time.monotonic() - self._last_activity) >= self.idle_timeout_s:
                self.stop()
                return

    def stop(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self.pool.close_all()
        _clear_daemon_info(expected_pid=os.getpid(), data_dir=self.data_dir)


def call_daemon(
    command: str,
    params: dict[str, Any] | None = None,
    *,
    data_dir: Path | str | None = None,
    timeout: float = 60.0,
    info: dict[str, Any] | None = None,
    mutating: bool = False,
) -> tuple[dict[str, Any], int] | None:
    """Send a command to a running loopback daemon; return None if no live daemon is present."""
    if info is None:
        info = read_daemon_info(data_dir)
    if info is None or info.get("host") != "127.0.0.1":
        return None
    try:
        port = int(info["port"])
        token = info["token"]
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 < port < 65536) or not isinstance(token, str) or not token:
        return None
    url = f"http://127.0.0.1:{port}/rpc"
    payload = json.dumps({"command": command, "params": params or {}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            env = parsed["envelope"]
            if not isinstance(env, dict):
                raise ValueError("Invalid daemon response envelope")
            return env, int(parsed["exit_code"])
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError) as exc:
        if mutating and not (
            isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, ConnectionRefusedError)
        ):
            err_env = Envelope.failure(
                command,
                RuntimeError("daemon_response_lost"),
                code=ErrorCode.NEEDS_REVIEW,
                retryable=False,
                details={"state": "NEEDS_REVIEW", "error": "daemon_response_lost"},
            )
            return err_env.to_dict(), 1
        return None


def spawn_detached_daemon(
    *,
    port: int = 0,
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Spawn a detached background daemon subprocess and wait until ``daemon.json`` is ready."""
    existing = call_daemon("health", data_dir=data_dir, timeout=2.0)
    if existing is not None:
        env, _ = existing
        if env.get("ok") and isinstance(env.get("data"), dict):
            return env["data"]

    cmd = [
        sys.executable,
        "-m",
        "agent_mobile_auto.cli",
        "daemon",
        "serve",
        "--port",
        str(int(port)),
        "--idle-timeout",
        str(float(idle_timeout_s)),
    ]
    if data_dir is not None:
        cmd.extend(["--data-dir", str(data_dir)])

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        res = call_daemon("health", data_dir=data_dir, timeout=1.5)
        if res is not None and res[0].get("ok"):
            return dict(res[0]["data"])
        time.sleep(0.1)
    raise RuntimeError("Timed out waiting for background agent-mobile daemon to become ready")
