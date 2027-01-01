"""Shared device discovery, tracker persistence, adapter factory, and batch pipeline runner."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from agent_mobile_auto.adapters import AndroidAdapter, AndroidDriverMode, IosAdapter
from agent_mobile_auto.assertions import evaluate_ui_assertions
from agent_mobile_auto.backends.ios_device import IosDeviceBackend, IosDeviceError
from agent_mobile_auto.errors import InvalidArgsError, MobileAutoError, StaleSnapshotError
from agent_mobile_auto.guards import ATTEMPT_ID_RE
from agent_mobile_auto.locators import is_semantic_locator
from agent_mobile_auto.paths import resolve_adb_exe
from agent_mobile_auto.protocol import parse_scoped_ref
from agent_mobile_auto.snapshot import SnapshotTracker

MUTATING_BATCH_ACTIONS = frozenset(
    {
        "tap",
        "tap_xy",
        "tap_rel",
        "long_press",
        "swipe",
        "swipe_xy",
        "type",
        "type_text",
        "input",
        "press_key",
        "launch",
        "launch_app",
        "stop",
        "stop_app",
        "open_url",
        "home",
        "back",
    }
)


def list_all_devices() -> dict[str, Any]:
    """Discover connected Android (ADB) and iOS (pymobiledevice3) devices."""
    android_devices: list[dict[str, str]] = []
    try:
        out = subprocess.check_output(
            [resolve_adb_exe(), "devices", "-l"],
            text=True,
            errors="ignore",
            timeout=10,
        )
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("*") or line.lower().startswith("list of devices"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] in {"device", "offline", "unauthorized", "recovery", "sideload"}:
                android_devices.append(
                    {"serial": parts[0], "state": parts[1], "detail": " ".join(parts[2:])}
                )
    except (OSError, subprocess.SubprocessError) as exc:
        android_devices = [{"error": str(exc)}]

    ios_devices: list[dict[str, Any]] = []
    try:
        for d in IosDeviceBackend.list_devices(timeout=10.0):
            ios_devices.append(
                {
                    "udid": d.get("Identifier") or d.get("UDID"),
                    "name": d.get("DeviceName"),
                    "product_type": d.get("ProductType"),
                    "ios_version": d.get("ProductVersion"),
                    "connection": d.get("ConnectionType"),
                }
            )
    except (IosDeviceError, OSError, subprocess.SubprocessError) as exc:
        ios_devices = [{"error": str(exc)}]

    return {"android": android_devices, "ios": ios_devices}


def _combine_output(res: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part.strip() for part in (res.stdout, res.stderr) if part and part.strip())


def adb_pair(host_port: str, code: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """Pair an Android 11+ device over WLAN wireless debugging."""
    res = subprocess.run(
        [resolve_adb_exe(), "pair", host_port.strip(), code.strip()],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(res)
    return {"ok": res.returncode == 0 and "successfully paired" in out.lower(), "output": out}


def adb_connect(host_port: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """Connect to an Android device over WLAN ADB."""
    res = subprocess.run(
        [resolve_adb_exe(), "connect", host_port.strip()],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(res)
    low = out.lower()
    ok = (
        res.returncode == 0
        and ("connected to" in low or "already connected" in low)
        and "failed to connect" not in low
        and "cannot connect" not in low
    )
    return {"ok": ok, "output": out}


def _parse_mdns_services(out: str) -> list[dict[str, str]]:
    services: list[dict[str, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.lower().startswith("list of "):
            continue
        parts = line.split()
        if len(parts) >= 3:
            services.append({"name": parts[0], "service": parts[1], "endpoint": parts[2]})
    return services


def adb_mdns_services(*, timeout: float = 10.0, wait_seconds: float = 2.0) -> list[dict[str, str]]:
    """List Android wireless debugging endpoints discovered via mDNS."""
    exe = resolve_adb_exe()
    res = subprocess.run(
        [exe, "mdns", "services"],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(res)
    if res.returncode != 0:
        raise RuntimeError(out or f"adb mdns services failed (rc={res.returncode})")

    services = _parse_mdns_services(out)
    if not services and wait_seconds > 0:
        delay = min(float(wait_seconds), max(0.0, float(timeout) / 2.0))
        if delay > 0:
            time.sleep(delay)
        res2 = subprocess.run(
            [exe, "mdns", "services"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            check=False,
        )
        out2 = _combine_output(res2)
        if res2.returncode != 0:
            raise RuntimeError(out2 or f"adb mdns services failed (rc={res2.returncode})")
        services = _parse_mdns_services(out2)
    return services


def load_tracker(state_path: Path, platform: str, device_id: str) -> SnapshotTracker:
    """Load persisted SnapshotTracker and enforce strict (platform, device_id) binding."""
    norm_plat = platform.strip().lower()
    norm_dev = device_id.strip()
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StaleSnapshotError(f"State file {state_path} is unreadable: {exc}") from exc
        if isinstance(data, dict):
            st_plat = str(data.get("platform") or "").strip().lower()
            st_dev = str(data.get("device_id") or "").strip()
            if (st_plat, st_dev) != (norm_plat, norm_dev):
                raise StaleSnapshotError(
                    f"State file {state_path} belongs to {st_plat}:{st_dev}, cannot load for {norm_plat}:{norm_dev}"
                )
            return SnapshotTracker.from_state_dict(data)
    return SnapshotTracker(device_id=norm_dev, platform=norm_plat)


def save_tracker(state_path: Path, tracker: SnapshotTracker) -> None:
    """Atomically persist SnapshotTracker JSON state."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(tracker.to_state_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(state_path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def make_adapter(
    platform: str,
    device_id: str,
    *,
    driver: AndroidDriverMode = "u2",
    wda_port: int = 8100,
    wda_bundle_id: str | None = None,
    signing_expires_at: str | None = None,
    tracker: SnapshotTracker | None = None,
    lock_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
    verify_before_tap: bool = True,
    allow_unverified_port: bool = False,
) -> AndroidAdapter | IosAdapter:
    plat = platform.strip().lower()
    if plat == "android":
        return AndroidAdapter(
            device_id,
            driver=driver,
            tracker=tracker,
            lock_dir=lock_dir,
            verify_before_tap=verify_before_tap,
        )
    if plat == "ios":
        exp = signing_expires_at or os.environ.get("AGENT_MOBILE_WDA_SIGNING_EXPIRES_AT")
        bid = wda_bundle_id or os.environ.get("AGENT_MOBILE_WDA_BUNDLE_ID")
        return IosAdapter(
            device_id,
            port=wda_port,
            wda_bundle_id=bid,
            signing_expires_at=exp,
            tracker=tracker,
            lock_dir=lock_dir,
            state_dir=state_dir,
            verify_before_tap=verify_before_tap,
            allow_unverified_port=allow_unverified_port,
        )
    raise InvalidArgsError(f"Unsupported platform {platform!r}; expected 'android' or 'ios'")


def batch_requires_write(steps: list[dict[str, Any]]) -> bool:
    return any(str(s.get("action") or s.get("command") or "").strip().lower() in MUTATING_BATCH_ACTIONS for s in steps)


def _report_batch_progress(stage: str, progress_file: Path | str | None = None) -> None:
    """Best-effort ASCII stage token writer for external monitors; never writes content."""
    target = str(progress_file) if progress_file is not None else os.environ.get("AGENT_MOBILE_PROGRESS_FILE", "").strip()
    if not target or not stage:
        return
    try:
        with open(target, "a", encoding="ascii") as handle:
            handle.write(stage + "\n")
    except OSError:
        pass


def execute_batch(
    adapter: AndroidAdapter | IosAdapter,
    steps: list[dict[str, Any]],
    *,
    stop_on_error: bool = True,
    receipt: bool = False,
    attempt_id: str | None = None,
    progress_file: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a multi-step action pipeline within a single live adapter session."""
    clean_attempt_id: str | None = None
    if attempt_id is not None:
        cand = str(attempt_id).strip()
        if not ATTEMPT_ID_RE.fullmatch(cand):
            raise InvalidArgsError(
                f"Invalid attempt_id {attempt_id!r}; expected 6..64 [A-Za-z0-9_-]",
                details={"attempt_id": cand[:64]},
            )
        clean_attempt_id = cand

    if not isinstance(steps, list) or not steps:
        raise InvalidArgsError(
            "batch steps must be a non-empty JSON array",
            details={"attempt_id": clean_attempt_id} if clean_attempt_id else None,
        )

    results: list[dict[str, Any]] = []
    completed = 0
    failures = 0
    first_failure: dict[str, Any] | None = None
    first_error_code: str | None = None
    state = "SUCCESS"
    mutated = False
    uncertain_any = False
    started = time.perf_counter()
    _report_batch_progress("batch_start", progress_file)

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise InvalidArgsError(
                f"batch step[{idx}] must be an object",
                details={"attempt_id": clean_attempt_id} if clean_attempt_id else None,
            )
        action = str(step.get("action") or step.get("command") or "").strip().lower()
        if not action:
            raise InvalidArgsError(
                f"batch step[{idx}] missing 'action'",
                details={"attempt_id": clean_attempt_id} if clean_attempt_id else None,
            )

        is_mutating = action in MUTATING_BATCH_ACTIONS
        _report_batch_progress(f"step:{idx}:{action[:32]}", progress_file)
        t0 = time.perf_counter()
        try:
            verify_frame = bool(step.get("verify_frame_change", False))
            before_png = adapter.screenshot() if verify_frame else None
            if is_mutating:
                mutated = True
            out = _run_single_batch_step(adapter, action, step, include_details=not receipt)
            uncertain = out.get("state") == "NEEDS_REVIEW"
            if uncertain:
                uncertain_any = True
            if before_png is not None and not uncertain:
                threshold = int(step.get("frame_threshold", 3))
                out["frame_diff"] = adapter.verify_frame_change(before_png, threshold=threshold)
            step_ok = bool(out.get("ok", True)) and not uncertain
            details: dict[str, Any] = {"result": out}
        except Exception as exc:
            uncertain = False
            step_ok = False
            if first_error_code is None and isinstance(exc, MobileAutoError):
                first_error_code = str(exc.code)
            details = {"error": str(exc)}

        completed += 1
        if not receipt:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            results.append({"index": idx, "action": action, "ok": step_ok, "ms": ms, **details})
        if not step_ok:
            failures += 1
            if first_failure is None:
                first_failure = {"index": idx, "action": action[:64]}
            state = "NEEDS_REVIEW" if uncertain else "FAILED"
            if stop_on_error or uncertain:
                break

    _report_batch_progress(f"batch_done:{state.lower()}", progress_file)
    phase = "possibly_mutated" if uncertain_any else ("mutated" if mutated else "untouched")
    summary: dict[str, Any] = {
        "ok": failures == 0,
        "completed": completed,
        "total": len(steps),
    }
    if clean_attempt_id is not None:
        summary["attempt_id"] = clean_attempt_id
    if receipt:
        payload: dict[str, Any] = {
            **summary,
            "state": state,
            "phase": phase,
            "failures": failures,
            "first_failure": first_failure,
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
        }
        if first_error_code is not None:
            payload["error_code"] = first_error_code
        return payload
    return {
        **summary,
        "phase": phase,
        "steps": results,
    }


def _resolve_batch_snapshot_id(adapter: AndroidAdapter | IosAdapter, raw: str | None) -> str | None:
    if raw is None:
        return None
    if raw.strip().lower() == "latest":
        if adapter.tracker.latest is None:
            raise StaleSnapshotError("No snapshot captured in session yet for 'latest'")
        return adapter.tracker.latest.snapshot_id
    return raw.strip()


def _run_single_batch_step(
    adapter: AndroidAdapter | IosAdapter,
    action: str,
    step: dict[str, Any],
    *,
    include_details: bool = True,
) -> dict[str, Any]:
    if action == "observe":
        mode = step.get("mode", "compact") if include_details else "full"
        interactive_only = bool(step.get("interactive_only", False))
        snap, rendered = adapter.observe(mode=mode, interactive_only=interactive_only)
        if not include_details:
            return {"ok": True}
        return {
            "ok": True,
            "snapshot_id": snap.snapshot_id,
            "generation": snap.generation,
            "foreground_app": snap.foreground_app,
            "element_count": len(snap.elements),
            "text": rendered,
        }

    if action == "find":
        if step.get("locator"):
            snap, matches = adapter.find_locator(
                str(step["locator"]),
                refresh=bool(step.get("refresh", False)),
            )
        else:
            if step.get("refresh") or adapter.tracker.latest is None:
                snap, _ = adapter.observe(mode="full")
            else:
                snap = adapter.tracker.latest
            assert snap is not None
            matches = snap.find(
                text=step.get("text"),
                exact=bool(step.get("exact", False)),
                role=step.get("role"),
                resource_id=step.get("resource_id"),
                interactive_only=bool(step.get("interactive_only", False)),
            )
        if not include_details:
            return {"ok": True}
        return {
            "ok": True,
            "snapshot_id": snap.snapshot_id,
            "count": len(matches),
            "matches": [m.to_dict(snap.snapshot_id) for m in matches],
        }

    if action == "wait":
        snap, matches = adapter.wait_for(
            text=step.get("text"),
            exact=bool(step.get("exact", False)),
            role=step.get("role"),
            resource_id=step.get("resource_id"),
            app=step.get("app"),
            gone=bool(step.get("gone", False)),
            timeout_s=float(step.get("timeout_s", 10.0)),
            interval_s=float(step.get("interval_s", 0.4)),
        )
        return {
            "ok": True,
            "snapshot_id": snap.snapshot_id,
            "foreground_app": snap.foreground_app,
            "matched": len(matches),
            "matches": [m.to_dict(snap.snapshot_id) for m in matches],
        }

    if action == "wait_stable":
        res = adapter.wait_stable(
            stable_ms=float(step.get("stable_ms", 600.0)),
            min_stable_samples=int(step.get("min_stable_samples", 2)),
            timeout_s=float(step.get("timeout_s", 10.0)),
            interval_s=float(step.get("interval_s", 0.25)),
            check_frame=bool(step.get("check_frame", False)),
            frame_threshold=int(step.get("frame_threshold", 2)),
            ignore_bounds_jitter_px=int(step.get("ignore_bounds_jitter_px", 0)),
            expected_app=step.get("expected_app") or step.get("app"),
            abort_on_crash=bool(step.get("abort_on_crash", False)),
            crash_package=step.get("crash_package"),
        )
        return {"ok": True, **res.to_dict()}

    if action == "wait_until":
        res = adapter.wait_until(
            assertions=step.get("assertions"),
            text=step.get("text"),
            exact=bool(step.get("exact", False)),
            role=step.get("role"),
            resource_id=step.get("resource_id"),
            app=step.get("app"),
            gone=bool(step.get("gone", False)),
            settle_ms=float(step.get("settle_ms", step.get("stable_ms", 0.0))),
            min_stable_samples=int(step.get("min_stable_samples", 2)),
            timeout_s=float(step.get("timeout_s", 10.0)),
            interval_s=float(step.get("interval_s", 0.25)),
            check_frame=bool(step.get("check_frame", False)),
            frame_threshold=int(step.get("frame_threshold", 2)),
            ignore_bounds_jitter_px=int(step.get("ignore_bounds_jitter_px", 0)),
            expected_app=step.get("expected_app"),
            abort_on_crash=bool(step.get("abort_on_crash", False)),
            crash_package=step.get("crash_package"),
        )
        return {"ok": True, **res.to_dict()}

    if action == "tap":
        if step.get("locator"):
            return adapter.tap_locator(
                str(step["locator"]),
                refresh=bool(step.get("refresh", True)),
            ).to_dict()
        explicit_snap = _resolve_batch_snapshot_id(adapter, step.get("snapshot_id"))
        if step.get("ref"):
            raw_ref = str(step["ref"])
            if is_semantic_locator(raw_ref):
                return adapter.tap_locator(raw_ref, refresh=bool(step.get("refresh", True))).to_dict()
            if raw_ref.lower().startswith("latest:") or raw_ref.lower().startswith("@latest:"):
                ref_only = raw_ref.split(":", 1)[1]
                snap_id = _resolve_batch_snapshot_id(adapter, "latest")
                assert snap_id is not None
                ref_id = ref_only
            else:
                snap_id, ref_id = parse_scoped_ref(raw_ref, explicit_snap)
            return adapter.tap(ref_id, snap_id).to_dict()
        if step.get("rx") is not None and step.get("ry") is not None:
            return adapter.tap_rel(float(step["rx"]), float(step["ry"]), explicit_snap).to_dict()
        if step.get("x") is not None and step.get("y") is not None:
            if not explicit_snap:
                raise InvalidArgsError("batch tap with x/y requires snapshot_id (or 'latest')")
            return adapter.tap_xy(int(step["x"]), int(step["y"]), explicit_snap).to_dict()
        raise InvalidArgsError("batch tap requires 'locator', 'ref', ('rx','ry'), or ('x','y')")

    if action == "tap_rel":
        explicit_snap = _resolve_batch_snapshot_id(adapter, step.get("snapshot_id"))
        if step.get("verify") is False:
            try:
                return adapter.tap_rel(
                    float(step["rx"]), float(step["ry"]), explicit_snap, verify=False
                ).to_dict()
            except TypeError:
                orig_verify = adapter.verify_before_tap
                adapter.verify_before_tap = False
                try:
                    return adapter.tap_rel(float(step["rx"]), float(step["ry"]), explicit_snap).to_dict()
                finally:
                    adapter.verify_before_tap = orig_verify
        return adapter.tap_rel(float(step["rx"]), float(step["ry"]), explicit_snap).to_dict()

    if action == "tap_xy":
        explicit_snap = _resolve_batch_snapshot_id(adapter, step.get("snapshot_id"))
        if not explicit_snap:
            raise InvalidArgsError("batch tap_xy requires snapshot_id (or 'latest')")
        if step.get("verify") is False:
            try:
                return adapter.tap_xy(int(step["x"]), int(step["y"]), explicit_snap, verify=False).to_dict()
            except TypeError:
                orig_verify = adapter.verify_before_tap
                adapter.verify_before_tap = False
                try:
                    return adapter.tap_xy(int(step["x"]), int(step["y"]), explicit_snap).to_dict()
                finally:
                    adapter.verify_before_tap = orig_verify
        return adapter.tap_xy(int(step["x"]), int(step["y"]), explicit_snap).to_dict()

    if action == "long_press":
        explicit_snap = _resolve_batch_snapshot_id(adapter, step.get("snapshot_id"))
        raw_ref = str(step.get("ref") or "")
        if raw_ref.lower().startswith("latest:") or raw_ref.lower().startswith("@latest:"):
            ref_id = raw_ref.split(":", 1)[1]
            snap_id = _resolve_batch_snapshot_id(adapter, "latest")
            assert snap_id is not None
        else:
            snap_id, ref_id = parse_scoped_ref(raw_ref, explicit_snap)
        return adapter.long_press(
            ref_id, snap_id, duration_ms=int(step.get("duration_ms", 800))
        ).to_dict()

    if action == "swipe":
        return adapter.swipe(
            step["direction"],
            distance=float(step.get("distance", 0.5)),
            duration_ms=int(step.get("duration_ms", 300)),
        ).to_dict()

    if action == "swipe_xy":
        return adapter.swipe_xy(
            int(step["x1"]),
            int(step["y1"]),
            int(step["x2"]),
            int(step["y2"]),
            duration_ms=int(step.get("duration_ms", 300)),
        ).to_dict()

    if action in {"type", "type_text", "input"}:
        return adapter.type_text(str(step["text"]), clear=bool(step.get("clear", False))).to_dict()

    if action in {"assert", "assert_ui"}:
        raw_assertions = step.get("assertions")
        if raw_assertions is None and isinstance(step.get("assertion"), dict):
            raw_assertions = [step["assertion"]]
        if not isinstance(raw_assertions, list):
            raise InvalidArgsError("batch assert step requires an 'assertions' list")
        refresh = bool(step.get("refresh", True))
        if refresh or adapter.tracker.latest is None:
            snap, _ = adapter.observe(mode="compact")
        else:
            snap = adapter.tracker.latest
        eval_res = evaluate_ui_assertions(snap, raw_assertions)
        return {**eval_res, "ok": bool(eval_res["passed"])}

    if action == "press_key":
        return adapter.press_key(str(step["key"])).to_dict()

    if action in {"launch", "launch_app"}:
        return adapter.launch_app(str(step["app"])).to_dict()

    if action in {"stop", "stop_app"}:
        return adapter.stop_app(str(step["app"])).to_dict()

    if action == "open_url":
        return adapter.open_url(str(step["url"]), app_id=step.get("app")).to_dict()

    if action == "home":
        return adapter.home().to_dict()

    if action == "back":
        return adapter.back().to_dict()

    if action == "sleep":
        ms = max(0, int(step.get("ms", 300)))
        time.sleep(ms / 1000.0)
        return {"ok": True, "slept_ms": ms}

    raise InvalidArgsError(f"Unsupported batch action {action!r}")
