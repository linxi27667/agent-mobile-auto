"""Code-First automation runner (ego-lite pattern) for single-turn conditional mobile workflows.

Executes a trusted Python snippet inside a single live device connection and exclusive lease,
exposing a clean ``mobile`` facade with semantic locators, normalized coordinates, App learnings,
perceptual frame diffing, and structured execution tracing.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from agent_mobile_auto.adapters import AndroidAdapter, IosAdapter
from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions
from agent_mobile_auto.errors import AssertionFailedError, InvalidArgsError
from agent_mobile_auto.learnings import AppLearning
from agent_mobile_auto.locators import is_semantic_locator
from agent_mobile_auto.logcat_audit import audit_logcat
from agent_mobile_auto.protocol import ObserveMode, SwipeDirection, parse_scoped_ref
from agent_mobile_auto.snapshot import UIElement, UISnapshot
from agent_mobile_auto.som import compare_frames


class MobileSession:
    """Ergonomic facade injected as ``mobile`` into Code-First ``exec`` scripts."""

    def __init__(self, adapter: AndroidAdapter | IosAdapter) -> None:
        self._adapter = adapter
        self.trace: list[dict[str, Any]] = []
        self.logs: list[str] = []

    @property
    def platform(self) -> str:
        return self._adapter.platform

    @property
    def device_id(self) -> str:
        return self._adapter.device_id

    @property
    def latest(self) -> UISnapshot | None:
        return self._adapter.tracker.latest

    @property
    def elements(self) -> list[UIElement]:
        latest = self._adapter.tracker.latest
        return list(latest.elements) if latest is not None else []

    def log(self, *parts: Any) -> None:
        self.logs.append(" ".join(str(p) for p in parts))

    def _record(self, action: str, t0: float, ok: bool, detail: Any = None) -> None:
        self.trace.append(
            {
                "action": action,
                "ok": ok,
                "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "detail": detail,
            }
        )

    def observe(
        self,
        mode: ObserveMode = "compact",
        *,
        interactive_only: bool = False,
    ) -> UISnapshot:
        t0 = time.perf_counter()
        snap, _ = self._adapter.observe(mode=mode, interactive_only=interactive_only)
        self._record(
            "observe",
            t0,
            True,
            {
                "snapshot_id": snap.snapshot_id,
                "foreground_app": snap.foreground_app,
                "element_count": len(snap.elements),
            },
        )
        return snap

    def find(
        self,
        locator: str | None = None,
        *,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        interactive_only: bool = False,
        refresh: bool = False,
    ) -> list[UIElement]:
        t0 = time.perf_counter()
        if locator and is_semantic_locator(locator):
            snap, matches = self._adapter.find_locator(locator, refresh=refresh)
        else:
            snap, matches = self._adapter.find(
                text=text,
                exact=exact,
                role=role,
                resource_id=resource_id,
                interactive_only=interactive_only,
                refresh=refresh,
            )
        self._record("find", t0, True, {"snapshot_id": snap.snapshot_id, "count": len(matches)})
        return matches

    def wait(
        self,
        *,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        app: str | None = None,
        gone: bool = False,
        timeout_s: float = 10.0,
        interval_s: float = 0.4,
    ) -> UISnapshot:
        t0 = time.perf_counter()
        snap, matches = self._adapter.wait_for(
            text=text,
            exact=exact,
            role=role,
            resource_id=resource_id,
            app=app,
            gone=gone,
            timeout_s=timeout_s,
            interval_s=interval_s,
        )
        self._record("wait", t0, True, {"snapshot_id": snap.snapshot_id, "matched": len(matches)})
        return snap

    def wait_stable(
        self,
        *,
        stable_ms: float = 600.0,
        min_stable_samples: int = 2,
        timeout_s: float = 10.0,
        interval_s: float = 0.25,
        check_frame: bool = False,
        frame_threshold: int = 2,
        ignore_bounds_jitter_px: int = 0,
        expected_app: str | None = None,
        abort_on_crash: bool = False,
        crash_package: str | None = None,
    ) -> UISnapshot:
        t0 = time.perf_counter()
        res = self._adapter.wait_stable(
            stable_ms=stable_ms,
            min_stable_samples=min_stable_samples,
            timeout_s=timeout_s,
            interval_s=interval_s,
            check_frame=check_frame,
            frame_threshold=frame_threshold,
            ignore_bounds_jitter_px=ignore_bounds_jitter_px,
            expected_app=expected_app,
            abort_on_crash=abort_on_crash,
            crash_package=crash_package,
        )
        self._record("wait_stable", t0, True, res.to_dict())
        return res.snapshot

    def wait_until(
        self,
        *,
        predicate: Any | None = None,
        assertions: list[dict[str, Any]] | None = None,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        app: str | None = None,
        gone: bool = False,
        settle_ms: float = 0.0,
        timeout_s: float = 10.0,
        interval_s: float = 0.25,
        check_frame: bool = False,
        frame_threshold: int = 2,
        abort_on_crash: bool = False,
        crash_package: str | None = None,
    ) -> UISnapshot:
        t0 = time.perf_counter()
        res = self._adapter.wait_until(
            predicate=predicate,
            assertions=assertions,
            text=text,
            exact=exact,
            role=role,
            resource_id=resource_id,
            app=app,
            gone=gone,
            settle_ms=settle_ms,
            timeout_s=timeout_s,
            interval_s=interval_s,
            check_frame=check_frame,
            frame_threshold=frame_threshold,
            abort_on_crash=abort_on_crash,
            crash_package=crash_package,
        )
        self._record("wait_until", t0, True, res.to_dict())
        return res.snapshot

    def tap(
        self,
        target: str,
        *,
        snapshot_id: str | None = None,
        refresh: bool = True,
    ) -> dict[str, Any]:
        """Tap either a semantic locator (``role:Button[name='OK']``) or a scoped ref."""
        t0 = time.perf_counter()
        if is_semantic_locator(target):
            res = self._adapter.tap_locator(target, refresh=refresh)
        else:
            if target.lower().startswith("latest:") or target.lower().startswith("@latest:"):
                if self._adapter.tracker.latest is None:
                    self.observe()
                assert self._adapter.tracker.latest is not None
                snap_id = self._adapter.tracker.latest.snapshot_id
                ref_id = target.split(":", 1)[1]
            else:
                snap_id, ref_id = parse_scoped_ref(target, snapshot_id)
            res = self._adapter.tap(ref_id, snap_id)
        out = res.to_dict()
        self._record("tap", t0, res.ok, out["detail"])
        return out

    def tap_xy(
        self,
        x: int,
        y: int,
        *,
        snapshot_id: str | None = None,
        verify: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        sid = snapshot_id
        if sid is None:
            latest = self._adapter.tracker.latest
            if latest is not None and latest.generation == self._adapter.tracker.generation:
                sid = latest.snapshot_id
            else:
                sid = self.observe(mode="full").snapshot_id
        try:
            res = self._adapter.tap_xy(int(x), int(y), sid, verify=verify)  # type: ignore[call-arg]
        except TypeError:
            orig_verify = self._adapter.verify_before_tap
            if not verify:
                self._adapter.verify_before_tap = False
            try:
                res = self._adapter.tap_xy(int(x), int(y), sid)
            finally:
                self._adapter.verify_before_tap = orig_verify
        out = res.to_dict()
        self._record("tap_xy", t0, res.ok, out["detail"])
        return out

    def tap_rel(
        self,
        rx: float,
        ry: float,
        *,
        snapshot_id: str | None = None,
        verify: bool = True,
    ) -> dict[str, Any]:
        """Tap normalized relative coordinates (0.0..1.0)."""
        t0 = time.perf_counter()
        sid = snapshot_id or (self._adapter.tracker.latest.snapshot_id if self._adapter.tracker.latest else None)
        try:
            res = self._adapter.tap_rel(rx, ry, sid, verify=verify)  # type: ignore[call-arg]
        except TypeError:
            orig_verify = self._adapter.verify_before_tap
            if not verify:
                self._adapter.verify_before_tap = False
            try:
                res = self._adapter.tap_rel(rx, ry, sid)
            finally:
                self._adapter.verify_before_tap = orig_verify
        out = res.to_dict()
        self._record("tap_rel", t0, res.ok, out["detail"])
        return out

    def tap_region(self, region_name: str, *, app_id: str | None = None, verify: bool = True) -> dict[str, Any]:
        """Tap a named normalized region from the active App's ``learnings/`` profile."""
        learning = self.learning(app_id)
        if learning is None or region_name not in learning.relative_regions:
            raise InvalidArgsError(
                f"Region {region_name!r} not found in learnings for app={app_id or (self.latest.foreground_app if self.latest else '')!r}"
            )
        rx, ry = learning.relative_regions[region_name]
        return self.tap_rel(rx, ry, verify=verify)

    def long_press(
        self,
        target: str,
        *,
        duration_ms: int = 800,
        snapshot_id: str | None = None,
        refresh: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if is_semantic_locator(target):
            res = self._adapter.long_press_locator(target, duration_ms=duration_ms, refresh=refresh)
        else:
            snap_id, ref_id = parse_scoped_ref(target, snapshot_id)
            res = self._adapter.long_press(ref_id, snap_id, duration_ms=duration_ms)
        out = res.to_dict()
        self._record("long_press", t0, res.ok, out["detail"])
        return out

    def swipe(
        self,
        direction: SwipeDirection,
        *,
        distance: float = 0.5,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.swipe(direction, distance=distance, duration_ms=duration_ms)
        out = res.to_dict()
        self._record("swipe", t0, res.ok, out["detail"])
        return out

    def swipe_xy(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.swipe_xy(int(x1), int(y1), int(x2), int(y2), duration_ms=int(duration_ms))
        out = res.to_dict()
        self._record("swipe_xy", t0, res.ok, out["detail"])
        return out

    def dump_xml(self, *, compressed: bool = True) -> str:
        t0 = time.perf_counter()
        if hasattr(self._adapter, "dump_xml"):
            xml = str(self._adapter.dump_xml(compressed=compressed))  # type: ignore[union-attr]
        else:
            xml = self._adapter.observe(mode="full")[0].raw_xml
        self._record("dump_xml", t0, True, {"bytes": len(xml)})
        return xml

    def toast(self, *, timeout_s: float = 0.2, reset: bool = False) -> str:
        t0 = time.perf_counter()
        fn = getattr(self._adapter, "get_toast", None)
        msg = str(fn(timeout_s=timeout_s, reset=reset) or "") if callable(fn) else ""
        self._record("toast", t0, True, {"len": len(msg)})
        return msg

    def reset_toast(self) -> None:
        fn = getattr(self._adapter, "reset_toast", None)
        if callable(fn):
            fn()

    def type(self, text: str, *, clear: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.type_text(text, clear=clear)
        out = res.to_dict()
        self._record("type", t0, res.ok, out["detail"])
        return out

    def press_key(self, key: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.press_key(key)
        out = res.to_dict()
        self._record("press_key", t0, res.ok, out["detail"])
        return out

    def launch(self, app_id: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.launch_app(app_id)
        out = res.to_dict()
        self._record("launch", t0, res.ok, out["detail"])
        return out

    def stop(self, app_id: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.stop_app(app_id)
        out = res.to_dict()
        self._record("stop", t0, res.ok, out["detail"])
        return out

    def open_url(self, url: str, *, app_id: str | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.open_url(url, app_id=app_id)
        out = res.to_dict()
        self._record("open_url", t0, res.ok, out["detail"])
        return out

    def home(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.home()
        out = res.to_dict()
        self._record("home", t0, res.ok)
        return out

    def back(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        res = self._adapter.back()
        out = res.to_dict()
        self._record("back", t0, res.ok)
        return out

    def screenshot(self) -> bytes:
        t0 = time.perf_counter()
        data = self._adapter.screenshot()
        self._record("screenshot", t0, True, {"bytes": len(data)})
        return data

    def frame_changed(self, before_png: bytes, *, threshold: int = 3) -> dict[str, object]:
        t0 = time.perf_counter()
        after_png = self._adapter.screenshot()
        diff = compare_frames(before_png, after_png, threshold=threshold)
        self._record("frame_changed", t0, True, diff)
        return diff

    def learning(self, app_id: str | None = None) -> AppLearning | None:
        return self._adapter.get_learning(app_id)

    def assert_ui(
        self,
        assertions: list[dict[str, Any]],
        *,
        refresh: bool = True,
        raise_on_fail: bool = True,
    ) -> dict[str, Any]:
        """Evaluate deterministic UI assertions against the latest or freshly observed snapshot."""
        t0 = time.perf_counter()
        if refresh or self._adapter.tracker.latest is None:
            snap, _ = self._adapter.observe(mode="compact")
        else:
            snap = self._adapter.tracker.latest
        res = evaluate_ui_assertions(snap, assertions)
        self._record(
            "assert_ui",
            t0,
            bool(res["passed"]),
            {
                "snapshot_id": snap.snapshot_id,
                "passed": res["passed"],
                "passed_count": res["passed_count"],
                "failed_count": res["failed_count"],
            },
        )
        if raise_on_fail and not res["passed"]:
            raise AssertionFailedError(
                f"UI assertions failed ({res['failed_count']}/{res['total']} failed)",
                details=res,
            )
        return res

    def diff_snapshots(
        self,
        before: Any = None,
        after: Any = None,
    ) -> dict[str, Any]:
        """Diff two snapshots (defaults to previous vs latest, or latest vs fresh observe)."""
        t0 = time.perf_counter()
        if before is None and after is None:
            prev = self._adapter.tracker.previous
            curr = self._adapter.tracker.latest
            if curr is None:
                raise InvalidArgsError("No snapshots available to diff; call observe() first")
            if prev is None:
                prev = curr
                curr, _ = self._adapter.observe(mode="compact")
            diff = diff_snapshots(prev, curr)
        elif after is None:
            curr = self._adapter.tracker.latest
            if curr is None:
                curr, _ = self._adapter.observe(mode="compact")
            diff = diff_snapshots(before, curr)
        else:
            diff = diff_snapshots(before, after)
        self._record("diff_snapshots", t0, True, {"changed": diff["changed"], "counts": diff["counts"]})
        return diff

    def audit_logcat(
        self,
        *,
        package: str | None = None,
        lines: int = 1000,
        clear: bool = False,
        log_text: str | None = None,
    ) -> dict[str, Any]:
        """Audit provided logcat text or live device logcat for crashes, ANRs, OOMs, and StrictMode."""
        t0 = time.perf_counter()
        raw = log_text if log_text is not None else self._adapter.dump_logcat(lines=lines, clear=clear)
        res = audit_logcat(raw, package=package)
        self._record("audit_logcat", t0, bool(res["passed"]), {"incident_count": res["incident_count"]})
        return res

    def sleep(self, seconds: float) -> None:
        sec = max(0.0, float(seconds))
        time.sleep(sec)
        self.trace.append({"action": "sleep", "ok": True, "ms": round(sec * 1000.0, 1), "detail": None})


def run_code(
    adapter: AndroidAdapter | IosAdapter,
    code: str,
    *,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a Code-First Python workflow snippet against a live adapter session.

    The snippet receives ``mobile`` (``MobileSession``), ``json``, ``re``, ``time``, and any
    caller-supplied ``variables``. Assign to ``result`` to return structured data.
    """
    if not code or not code.strip():
        raise InvalidArgsError("exec code must be non-empty")

    session = MobileSession(adapter)
    scope: dict[str, Any] = {
        "mobile": session,
        "diff_snapshots": diff_snapshots,
        "evaluate_ui_assertions": evaluate_ui_assertions,
        "audit_logcat": audit_logcat,
        "json": json,
        "re": re,
        "time": time,
        "result": None,
        **(variables or {}),
    }

    t0 = time.perf_counter()
    compiled = compile(code, "<agent-mobile-exec>", "exec")
    exec(compiled, scope)  # noqa: S102 — trusted local automation workflow runner
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return {
        "ok": True,
        "ms": elapsed_ms,
        "result": scope.get("result"),
        "logs": session.logs,
        "step_count": len(session.trace),
        "trace": session.trace,
    }
