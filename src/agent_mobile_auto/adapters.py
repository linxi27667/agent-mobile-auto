"""Unified Android & iOS adapters implementing MobileBackend with safety invariants."""

from __future__ import annotations

import http.client
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from agent_mobile_auto.backends.android_adb import AndroidAdbBackend
from agent_mobile_auto.backends.android_u2 import AndroidU2Backend
from agent_mobile_auto.backends.ios_device import IosDeviceBackend
from agent_mobile_auto.backends.ios_wda import IosWdaBackend, IosWdaError, verify_port_owner
from agent_mobile_auto.errors import (
    ElementNotFoundError,
    InvalidArgsError,
    PortOwnershipError,
    StaleSnapshotError,
    UncertainActionError,
    UnsupportedActionError,
    WaitTimeoutError,
)
from agent_mobile_auto.learnings import AppLearning, load_app_learning
from agent_mobile_auto.lease import read_device_epoch
from agent_mobile_auto.locators import resolve_locator, resolve_unique_locator
from agent_mobile_auto.logcat_audit import fetch_android_logcat
from agent_mobile_auto.protocol import ActionResult, ObserveMode, SwipeDirection
from agent_mobile_auto.snapshot import (
    SnapshotTracker,
    UIElement,
    UISnapshot,
    parse_ui_xml,
    verify_element_still_valid,
)
from agent_mobile_auto.som import ImageFormat, compare_frames, render_som_overlay
from agent_mobile_auto.wait import StabilityResult, wait_stable, wait_until

AndroidDriverMode = Literal["u2", "adb"]
_EMPTY_HIERARCHY_XML = (
    "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\" />"
)


def _is_uncertain_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            TimeoutError,
            UncertainActionError,
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
            ConnectionResetError,
            BrokenPipeError,
        ),
    ):
        return True
    cls_name = type(exc).__name__.lower()
    if cls_name in {"readtimeout", "remotedisconnected", "incompleteread", "chunkedencodingerror"}:
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "timed out",
            "timeout",
            "remote end closed",
            "connection reset",
            "broken pipe",
            "incomplete read",
            "unexpected eof",
        )
    )


def _swipe_coords(
    width: int,
    height: int,
    direction: SwipeDirection,
    distance: float,
) -> tuple[int, int, int, int]:
    d = max(0.1, min(0.9, float(distance)))
    cx, cy = width // 2, height // 2
    half_h = int((height * d) / 2)
    half_w = int((width * d) / 2)
    if direction == "up":
        return (cx, min(height - 10, cy + half_h), cx, max(10, cy - half_h))
    if direction == "down":
        return (cx, max(10, cy - half_h), cx, min(height - 10, cy + half_h))
    if direction == "left":
        return (min(width - 10, cx + half_w), cy, max(10, cx - half_w), cy)
    if direction == "right":
        return (max(10, cx - half_w), cy, min(width - 10, cx + half_w), cy)
    raise ValueError(f"Unsupported swipe direction: {direction!r}")


class _BaseAdapter:
    """Shared high-level observation, wait, SoM capture, and stale-check helpers."""

    platform: str
    device_id: str
    tracker: SnapshotTracker
    lock_dir: Path | str | None
    verify_before_tap: bool

    def observe(
        self,
        mode: ObserveMode = "compact",
        *,
        interactive_only: bool = False,
    ) -> tuple[UISnapshot, str]:
        raise NotImplementedError

    def screenshot(self) -> bytes:
        raise NotImplementedError

    def tap(self, ref: str, snapshot_id: str) -> ActionResult:
        raise NotImplementedError

    def long_press(self, ref: str, snapshot_id: str, duration_ms: int = 800) -> ActionResult:
        raise NotImplementedError

    def tap_xy(self, x: int, y: int, snapshot_id: str) -> ActionResult:
        raise NotImplementedError

    def get_learning(
        self,
        app_id: str | None = None,
        *,
        learnings_dir: Path | str | None = None,
    ) -> AppLearning | None:
        target = app_id or (self.tracker.latest.foreground_app if self.tracker.latest else "")
        return load_app_learning(target, learnings_dir=learnings_dir) if target else None

    def find_locator(
        self,
        locator: str,
        *,
        refresh: bool = False,
    ) -> tuple[UISnapshot, list[UIElement]]:
        latest = self.tracker.latest
        stale = latest is None or latest.generation != self.tracker.generation
        snap = self.observe(mode="full")[0] if (refresh or stale) else latest
        assert snap is not None
        return snap, resolve_locator(snap, locator)

    def tap_locator(self, locator: str, *, refresh: bool = True) -> ActionResult:
        """Resolve an ego-lite semantic locator and tap the matched element."""
        latest = self.tracker.latest
        stale = latest is None or latest.generation != self.tracker.generation
        refreshed = bool(refresh or stale)
        snap = self.observe(mode="full")[0] if refreshed else latest
        assert snap is not None
        el = resolve_unique_locator(snap, locator)
        if refreshed:
            try:
                res = self.tap(el.ref, snap.snapshot_id, verify=False)  # type: ignore[call-arg]
            except TypeError:
                res = self.tap(el.ref, snap.snapshot_id)
        else:
            res = self.tap(el.ref, snap.snapshot_id)
        res.detail["locator"] = locator
        return res

    def long_press_locator(
        self,
        locator: str,
        *,
        duration_ms: int = 800,
        refresh: bool = True,
    ) -> ActionResult:
        """Resolve a semantic locator and long-press the matched element."""
        latest = self.tracker.latest
        stale = latest is None or latest.generation != self.tracker.generation
        snap = self.observe(mode="full")[0] if (refresh or stale) else latest
        assert snap is not None
        el = resolve_unique_locator(snap, locator)
        res = self.long_press(el.ref, snap.snapshot_id, duration_ms=duration_ms)
        res.detail["locator"] = locator
        return res

    def tap_rel(
        self,
        rx: float,
        ry: float,
        snapshot_id: str | None = None,
        *,
        verify: bool | None = None,
    ) -> ActionResult:
        """Tap normalized screen coordinates (0.0..1.0) scaled to current device resolution."""
        fx, fy = float(rx), float(ry)
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            raise InvalidArgsError(f"Normalized coordinates must be in [0.0, 1.0], got ({fx}, {fy})")
        refreshed = snapshot_id is None
        if refreshed:
            snap, _ = self.observe(mode="full")
            sid = snap.snapshot_id
        else:
            sid = snapshot_id
            snap = self.tracker.latest
            if snap is None or snap.snapshot_id != sid:
                raise StaleSnapshotError(f"Snapshot {sid!r} is not active; call observe() first")
        sw, sh = snap.screen_size
        if sw <= 0 or sh <= 0:
            raise InvalidArgsError(f"Cannot resolve relative coords without valid screen_size ({sw}x{sh})")
        px = min(sw - 1, max(0, int(round(sw * fx))))
        py = min(sh - 1, max(0, int(round(sh * fy))))
        eff_verify = False if (verify is None and refreshed) else verify
        if eff_verify is not None:
            try:
                res = self.tap_xy(px, py, sid, verify=eff_verify)  # type: ignore[call-arg]
            except TypeError:
                res = self.tap_xy(px, py, sid)
        else:
            res = self.tap_xy(px, py, sid)
        res.detail["rel"] = [round(fx, 4), round(fy, 4)]
        return res

    def verify_frame_change(
        self,
        before_png: bytes,
        *,
        threshold: int = 3,
    ) -> dict[str, object]:
        """Capture a fresh screenshot and verify perceptual dHash delta against ``before_png``."""
        after_png = self.screenshot()
        return compare_frames(before_png, after_png, threshold=threshold)

    def find(
        self,
        *,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        interactive_only: bool = False,
        refresh: bool = False,
    ) -> tuple[UISnapshot, list[UIElement]]:
        if refresh or self.tracker.latest is None:
            snap, _ = self.observe(mode="compact")
        else:
            snap = self.tracker.latest
        matches = snap.find(
            text=text,
            exact=exact,
            role=role,
            resource_id=resource_id,
            interactive_only=interactive_only,
        )
        return snap, matches

    def wait_for(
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
    ) -> tuple[UISnapshot, list[UIElement]]:
        """Poll UI until matching element/app appears (or disappears when ``gone=True``)."""
        if not any((text, role, resource_id, app)):
            raise ValueError("wait_for requires at least one condition (text, role, resource_id, or app)")
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        last_snap: UISnapshot | None = None
        while True:
            snap, _ = self.observe(mode="full")
            last_snap = snap
            if app and not any((text, role, resource_id)):
                matched = snap.foreground_app == app
                if (not gone and matched) or (gone and not matched):
                    return snap, []
            else:
                app_ok = (not app) or (snap.foreground_app == app)
                matches = (
                    snap.find(text=text, exact=exact, role=role, resource_id=resource_id)
                    if app_ok
                    else []
                )
                if (not gone and matches) or (gone and not matches):
                    return snap, matches
            if time.monotonic() >= deadline:
                cond = ", ".join(
                    f"{k}={v!r}"
                    for k, v in (
                        ("text", text),
                        ("role", role),
                        ("resource_id", resource_id),
                        ("app", app),
                        ("gone", gone),
                    )
                    if v
                )
                raise WaitTimeoutError(
                    f"Timed out after {timeout_s:.1f}s waiting for ({cond}); "
                    f"foreground_app={last_snap.foreground_app!r}"
                )
            time.sleep(max(0.05, float(interval_s)))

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
        guard: Any | None = None,
        abort_on_crash: bool = False,
        crash_package: str | None = None,
        logcat_lines: int = 200,
    ) -> StabilityResult:
        """Wait until consecutive UI snapshots (and optional frame dHash) settle deterministically."""
        return wait_stable(
            self,
            stable_ms=stable_ms,
            min_stable_samples=min_stable_samples,
            timeout_s=timeout_s,
            interval_s=interval_s,
            check_frame=check_frame,
            frame_threshold=frame_threshold,
            ignore_bounds_jitter_px=ignore_bounds_jitter_px,
            expected_app=expected_app,
            guard=guard,
            abort_on_crash=abort_on_crash,
            crash_package=crash_package,
            logcat_lines=logcat_lines,
        )

    def wait_until(
        self,
        *,
        predicate: Callable[[UISnapshot], bool] | None = None,
        assertions: list[dict[str, Any]] | None = None,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        app: str | None = None,
        gone: bool = False,
        settle_ms: float = 0.0,
        min_stable_samples: int = 2,
        timeout_s: float = 10.0,
        interval_s: float = 0.25,
        check_frame: bool = False,
        frame_threshold: int = 2,
        ignore_bounds_jitter_px: int = 0,
        expected_app: str | None = None,
        guard: Any | None = None,
        abort_on_crash: bool = False,
        crash_package: str | None = None,
        logcat_lines: int = 200,
    ) -> StabilityResult:
        """Wait until a predicate/assertion/selector matches and optionally settles."""
        return wait_until(
            self,
            predicate=predicate,
            assertions=assertions,
            text=text,
            exact=exact,
            role=role,
            resource_id=resource_id,
            app=app,
            gone=gone,
            settle_ms=settle_ms,
            min_stable_samples=min_stable_samples,
            timeout_s=timeout_s,
            interval_s=interval_s,
            check_frame=check_frame,
            frame_threshold=frame_threshold,
            ignore_bounds_jitter_px=ignore_bounds_jitter_px,
            expected_app=expected_app,
            guard=guard,
            abort_on_crash=abort_on_crash,
            crash_package=crash_package,
            logcat_lines=logcat_lines,
        )

    def screenshot_som(
        self,
        *,
        interactive_only: bool = True,
        max_width: int | None = None,
        image_format: ImageFormat = "PNG",
        quality: int = 85,
    ) -> tuple[UISnapshot, bytes, list[dict[str, object]]]:
        """Capture synchronized snapshot + Set-of-Mark annotated screenshot."""
        snap, _ = self.observe(mode="full")
        raw_png = self.screenshot()
        som_bytes, marks = render_som_overlay(
            raw_png,
            snap,
            interactive_only=interactive_only,
            max_width=max_width,
            image_format=image_format,
            quality=quality,
        )
        return snap, som_bytes, marks


class AndroidAdapter(_BaseAdapter):
    """Unified Android adapter backed by uiautomator2 (default) or pure-ADB fallback."""

    platform = "android"

    def __init__(
        self,
        serial: str,
        *,
        driver: AndroidDriverMode = "u2",
        command_timeout: float = 20.0,
        backend_factory: Callable[[str, float], Any] | None = None,
        tracker: SnapshotTracker | None = None,
        lock_dir: Path | str | None = None,
        verify_before_tap: bool = True,
    ) -> None:
        if not serial or not serial.strip():
            raise ValueError("serial must be non-empty")
        self.device_id = serial.strip()
        self.driver: AndroidDriverMode = driver
        self.command_timeout = float(command_timeout)
        if backend_factory is not None:
            self._backend_factory = backend_factory
        elif driver == "adb":
            self._backend_factory = AndroidAdbBackend
        else:
            self._backend_factory = AndroidU2Backend
        self._drv: Any = None
        self.lock_dir = lock_dir
        self.verify_before_tap = bool(verify_before_tap)
        self._cached_screen_size: tuple[int, int] | None = None
        self._prefer_native_set_text: bool = False
        self._prefer_clipboard_input: bool = False
        self._accessibility_shielded: bool = False
        self.last_observe_degraded: bool = False
        self.last_observe_degraded_reason: str = ""
        self._last_observe_mono: float = 0.0
        if tracker is not None:
            if (
                tracker.platform.strip().lower() != self.platform
                or tracker.device_id.strip() != self.device_id
            ):
                raise ValueError(
                    f"Tracker mismatch: expected android:{self.device_id}, got {tracker.platform}:{tracker.device_id}"
                )
            self.tracker = tracker
        else:
            self.tracker = SnapshotTracker(device_id=self.device_id, platform="android")

    def _require_driver(self) -> Any:
        if self._drv is None:
            self.connect()
        return self._drv

    def connect(self) -> None:
        if self._drv is None:
            self._drv = self._backend_factory(self.device_id, self.command_timeout)
        else:
            self._drv.reconnect()
            self._cached_screen_size = None
            self._prefer_native_set_text = False
            self._prefer_clipboard_input = False
            self._accessibility_shielded = False
            self.last_observe_degraded = False
            self.last_observe_degraded_reason = ""
            self._last_observe_mono = 0.0
            self.tracker.bump_generation("reconnect")

    def health_check(self) -> dict[str, Any]:
        drv = self._require_driver()
        hc = drv.health_check()
        hc["platform"] = "android"
        hc["device_id"] = self.device_id
        return hc

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "backend": self.driver,
            "ui_tree": "verified",
            "screenshot": "verified",
            "som_overlay": "verified",
            "tap": "verified",
            "long_press": "verified",
            "swipe": "verified",
            "type_text": "verified",
            "press_key": "verified",
            "app_launch": "verified",
            "list_apps": "verified",
            "back": "verified",
            "system_shell": "verified",
        }

    def get_foreground_app(self) -> str:
        return str(self._require_driver().foreground_app().get("package") or "")

    def _apply_app_learning(self, package: str) -> None:
        """Auto-apply per-app learnings hints (e.g. skip failing u2 hooks on WeChat)."""
        drv = self._drv
        if drv is None or not package:
            return
        learning = load_app_learning(package)
        self._prefer_native_set_text = False
        self._prefer_clipboard_input = False
        self._accessibility_shielded = False
        if learning is None:
            return
        if learning.prefer_adb_input and hasattr(drv, "_prefer_adb_input"):
            drv._prefer_adb_input = True
        if learning.prefer_adb_screenshot and hasattr(drv, "_prefer_adb_screenshot"):
            drv._prefer_adb_screenshot = True
        self._prefer_native_set_text = bool(getattr(learning, "prefer_native_set_text", False))
        self._prefer_clipboard_input = bool(getattr(learning, "prefer_clipboard_input", False))
        self._accessibility_shielded = bool(getattr(learning, "accessibility_shielded", False))

    def observe(
        self,
        mode: ObserveMode = "compact",
        *,
        interactive_only: bool = False,
    ) -> tuple[UISnapshot, str]:
        drv = self._require_driver()
        call_active = False
        audio_mode = ""
        if hasattr(drv, "is_call_active"):
            call_active, audio_mode = drv.is_call_active()
            if call_active and hasattr(drv, "enter_call_safe_mode"):
                drv.enter_call_safe_mode(f"active_call:{audio_mode}")
            elif not call_active and hasattr(drv, "clear_call_safe_mode_if_recovered"):
                drv.clear_call_safe_mode_if_recovered()

        fg = self.get_foreground_app()
        if self._cached_screen_size is not None and self._cached_screen_size != (0, 0) and fg:
            w, h = self._cached_screen_size
        elif call_active and hasattr(drv, "adb_screen_size"):
            adb_sz = drv.adb_screen_size()
            w, h = adb_sz if adb_sz is not None else (1080, 2400)
        else:
            try:
                info = drv.info()
                w = int(info.get("displayWidth") or 1080)
                h = int(info.get("displayHeight") or 2400)
                if w > 0 and h > 0:
                    self._cached_screen_size = (w, h)
                if not fg:
                    fg = str(info.get("currentPackageName") or "")
            except Exception:
                adb_sz = drv.adb_screen_size() if hasattr(drv, "adb_screen_size") else None
                w, h = adb_sz if adb_sz is not None else (1080, 2400)
        orientation = "landscape" if w > h else "portrait"
        self._apply_app_learning(fg)

        degraded_reason = ""
        if call_active and self._accessibility_shielded:
            xml = _EMPTY_HIERARCHY_XML
            degraded_reason = f"active_call:{audio_mode}"
        else:
            dump_timeout = 6.0 if call_active else min(self.command_timeout, 15.0)
            try:
                try:
                    xml = drv.dump_hierarchy(
                        compressed=True,
                        wait_idle_timeout=0.0,
                        http_timeout=dump_timeout,
                    )
                except TypeError:
                    xml = drv.dump_hierarchy(compressed=True, wait_idle_timeout=0.0)
            except Exception as exc:
                msg = str(exc).lower()
                if _is_uncertain_error(exc) or any(
                    tok in msg for tok in ("uiautomator", "timeout", "timed out", "http")
                ):
                    if hasattr(drv, "enter_call_safe_mode"):
                        drv.enter_call_safe_mode("uiautomator_timeout")
                    xml = _EMPTY_HIERARCHY_XML
                    degraded_reason = (
                        f"active_call:{audio_mode}" if call_active else "uiautomator_timeout"
                    )
                else:
                    raise

        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap, rendered = self.tracker.capture(
            xml,
            foreground_app=fg,
            orientation=orientation,
            screen_size=(w, h),
            lease_epoch=epoch,
            mode=mode,
            interactive_only=interactive_only,
        )
        self.last_observe_degraded = bool(degraded_reason)
        self.last_observe_degraded_reason = degraded_reason
        if degraded_reason:
            banner = (
                f"[DEGRADED:{degraded_reason}] UI tree unavailable; session switched to ADB screencap + "
                "ADB/scrcpy tap/swipe + scrcpy clipboard paste (IME preserved). "
                "Use mobile_screenshot + tap_xy/tap_rel + mobile_type."
            )
            rendered = f"{banner}\n{rendered}" if rendered else banner
        self._last_observe_mono = time.monotonic()
        return snap, rendered

    def dump_xml(self, *, compressed: bool = True) -> str:
        drv = self._require_driver()
        try:
            return str(drv.dump_hierarchy(compressed=compressed, wait_idle_timeout=0.0))
        except TypeError:
            return str(drv.dump_hierarchy(compressed=compressed))

    def reset_toast(self) -> None:
        drv = self._require_driver()
        fn = getattr(drv, "reset_toast", None)
        if callable(fn):
            fn()

    def get_toast(self, *, timeout_s: float = 0.2, reset: bool = False) -> str:
        drv = self._require_driver()
        fn = getattr(drv, "get_toast", None)
        if callable(fn):
            return str(fn(timeout=timeout_s, reset=reset) or "")
        return ""

    def screenshot(self) -> bytes:
        return bytes(self._require_driver().screenshot_bytes())

    def _verify_live_before_tap(
        self,
        expected_snap: UISnapshot,
        *,
        ref: str | None = None,
        point: tuple[int, int] | None = None,
    ) -> None:
        drv = self._require_driver()
        fg = self.get_foreground_app()
        if (
            expected_snap.foreground_app
            and fg
            and expected_snap.foreground_app != fg
        ):
            self.tracker.bump_generation("live_ui_changed")
            raise StaleSnapshotError(
                f"Foreground app changed from {expected_snap.foreground_app!r} to {fg!r}; re-observe before tapping"
            )
        # Fast path for accessibility-shielded apps (e.g. WeChat/games) when tapping by coordinate:
        # foreground app already verified above; skip redundant empty hierarchy dump.
        if ref is None and point is not None and not expected_snap.elements:
            return
        xml = drv.dump_hierarchy(compressed=True, wait_idle_timeout=0.0)
        live_snap = parse_ui_xml(
            xml,
            platform=self.platform,
            device_id=self.device_id,
            snapshot_id="__live_pre_tap__",
            generation=expected_snap.generation,
            foreground_app=fg or expected_snap.foreground_app,
            orientation=expected_snap.orientation,
            screen_size=expected_snap.screen_size,
            lease_epoch=expected_snap.lease_epoch,
        )
        try:
            verify_element_still_valid(expected_snap, live_snap, ref=ref, point=point)
        except StaleSnapshotError:
            self.tracker.bump_generation("live_ui_changed")
            raise

    def _run_mutating(
        self,
        action: str,
        fn: Callable[[], Any],
        detail: dict[str, Any],
        *,
        bump_on_success: bool = False,
    ) -> ActionResult:
        t0 = time.perf_counter()
        try:
            fn()
            if bump_on_success:
                self.tracker.bump_generation(action)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if _is_uncertain_error(exc):
                self.tracker.bump_generation("needs_review")
                return ActionResult(
                    ok=False,
                    state="NEEDS_REVIEW",
                    action=action,
                    ms=ms,
                    detail=detail,
                    error=str(exc),
                )
            raise
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return ActionResult(ok=True, state="SUCCESS", action=action, ms=ms, detail=detail)

    def tap(self, ref: str, snapshot_id: str, *, verify: bool | None = None) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        if ref not in snap.by_ref:
            raise ElementNotFoundError(f"Element ref {ref!r} not found in snapshot {snapshot_id!r}")
        cx, cy = snap.by_ref[ref].center
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, ref=ref)
        return self._run_mutating(
            "tap",
            lambda: self._require_driver().tap_xy(cx, cy),
            {"ref": ref, "x": cx, "y": cy, "snapshot_id": snapshot_id},
        )

    def long_press(
        self,
        ref: str,
        snapshot_id: str,
        duration_ms: int = 800,
        *,
        verify: bool | None = None,
    ) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        if ref not in snap.by_ref:
            raise ElementNotFoundError(f"Element ref {ref!r} not found in snapshot {snapshot_id!r}")
        cx, cy = snap.by_ref[ref].center
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, ref=ref)
        return self._run_mutating(
            "long_press",
            lambda: self._require_driver().long_click(cx, cy, duration=max(0.2, duration_ms / 1000.0)),
            {"ref": ref, "x": cx, "y": cy, "duration_ms": duration_ms, "snapshot_id": snapshot_id},
        )

    def tap_xy(self, x: int, y: int, snapshot_id: str, *, verify: bool | None = None) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        px, py = int(x), int(y)
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, point=(px, py))
        return self._run_mutating(
            "tap_xy",
            lambda: self._require_driver().tap_xy(px, py),
            {"x": px, "y": py, "snapshot_id": snapshot_id},
        )

    def swipe_xy(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> ActionResult:
        drv = self._require_driver()
        ix1, iy1, ix2, iy2 = int(x1), int(y1), int(x2), int(y2)
        return self._run_mutating(
            "swipe_xy",
            lambda: drv.swipe(ix1, iy1, ix2, iy2, duration=max(0.05, duration_ms / 1000.0)),
            {"from": [ix1, iy1], "to": [ix2, iy2]},
        )

    def swipe(
        self,
        direction: SwipeDirection,
        distance: float = 0.5,
        duration_ms: int = 300,
    ) -> ActionResult:
        drv = self._require_driver()
        if self.tracker.latest and self.tracker.latest.screen_size != (0, 0):
            w, h = self.tracker.latest.screen_size
        elif self._cached_screen_size is not None and self._cached_screen_size != (0, 0):
            w, h = self._cached_screen_size
        else:
            info = drv.info()
            w = int(info.get("displayWidth") or 1080)
            h = int(info.get("displayHeight") or 2400)
            if w > 0 and h > 0:
                self._cached_screen_size = (w, h)
        x1, y1, x2, y2 = _swipe_coords(w, h, direction, distance)
        return self._run_mutating(
            "swipe",
            lambda: drv.swipe(x1, y1, x2, y2, duration=max(0.05, duration_ms / 1000.0)),
            {"direction": direction, "from": [x1, y1], "to": [x2, y2]},
        )

    def type_text(
        self,
        text: str,
        clear: bool = False,
        *,
        prefer_native_set_text: bool | None = None,
    ) -> ActionResult:
        drv = self._require_driver()
        if hasattr(drv, "is_call_active"):
            call_active, audio_mode = drv.is_call_active()
            if call_active and hasattr(drv, "enter_call_safe_mode"):
                drv.enter_call_safe_mode(f"active_call:{audio_mode}")
        # If the latest snapshot had 0 elements (accessibility-shielded app) or a11y is degraded,
        # prefer pure-control scrcpy / clipboard paste directly.
        empty_tree = bool(self.tracker.latest is not None and not self.tracker.latest.elements)
        drv_degraded = bool(getattr(drv, "_a11y_degraded", False))
        use_clipboard = empty_tree or self._prefer_clipboard_input or drv_degraded
        use_native = (
            self._prefer_native_set_text
            if prefer_native_set_text is None
            else bool(prefer_native_set_text)
        ) or drv_degraded

        def _do_type() -> None:
            try:
                drv.type_text(
                    text,
                    clear=clear,
                    prefer_clipboard=use_clipboard,
                    prefer_native_set_text=use_native,
                )
            except TypeError:
                try:
                    drv.type_text(text, clear=clear, prefer_clipboard=use_clipboard)
                except TypeError:
                    drv.type_text(text, clear=clear)

        res = self._run_mutating(
            "type_text",
            _do_type,
            {"len": len(text), "clear": clear},
        )
        method = str(getattr(drv, "last_type_method", "") or "")
        if res.ok and method:
            res.detail["method"] = method
        return res

    def press_key(self, key: str) -> ActionResult:
        return self._run_mutating(
            "press_key",
            lambda: self._require_driver().press_key(key),
            {"key": key},
            bump_on_success=key.strip().lower() in {"home", "back", "recent", "enter", "return"},
        )

    def launch_app(self, app_id: str) -> ActionResult:
        pkg = app_id.strip()

        def _launch() -> None:
            drv = self._require_driver()
            if "/" in pkg:
                pkg_name, activity = pkg.split("/", 1)
                drv.start_app(pkg_name, activity=activity)
            else:
                drv.start_app(pkg)

        return self._run_mutating("launch_app", _launch, {"app_id": pkg}, bump_on_success=True)

    def stop_app(self, app_id: str) -> ActionResult:
        pkg = app_id.strip()
        return self._run_mutating(
            "stop_app",
            lambda: self._require_driver().stop_app(pkg),
            {"app_id": pkg},
            bump_on_success=True,
        )

    def open_url(self, url: str, *, app_id: str | None = None) -> ActionResult:
        clean = url.strip()
        if not clean:
            raise InvalidArgsError("url must be non-empty")
        return self._run_mutating(
            "open_url",
            lambda: self._require_driver().open_url(clean, package=app_id),
            {"url": clean, "app_id": app_id},
            bump_on_success=True,
        )

    def list_apps(self) -> list[dict[str, Any]]:
        return list(self._require_driver().list_apps())

    def dump_logcat(self, *, lines: int = 1000, clear: bool = False) -> str:
        drv = self._require_driver()
        shell_fn = getattr(drv, "shell", None)
        if callable(shell_fn):
            n_lines = max(1, int(lines))
            out = str(shell_fn(["logcat", "-d", "-v", "threadtime", "-t", str(n_lines)]))
            if clear:
                shell_fn(["logcat", "-c"])
            return out
        return fetch_android_logcat(self.device_id, lines=lines, clear=clear)

    def home(self) -> ActionResult:
        return self._run_mutating(
            "home",
            lambda: self._require_driver().home(),
            {},
            bump_on_success=True,
        )

    def back(self) -> ActionResult:
        return self._run_mutating(
            "back",
            lambda: self._require_driver().back(),
            {},
            bump_on_success=True,
        )

    def close(self) -> None:
        if self._drv is not None:
            self._drv.close()
            self._drv = None
        self._cached_screen_size = None
        self._prefer_native_set_text = False
        self._prefer_clipboard_input = False
        self._accessibility_shielded = False
        self.last_observe_degraded = False
        self.last_observe_degraded_reason = ""
        self._last_observe_mono = 0.0


class IosAdapter(_BaseAdapter):
    """Unified iOS adapter backed by pymobiledevice3 (R0) + loopback WebDriverAgent (R1)."""

    platform = "ios"

    def __init__(
        self,
        udid: str,
        *,
        port: int = 8100,
        timeout: float = 30.0,
        wda_bundle_id: str | None = None,
        signing_expires_at: str | None = None,
        device_backend: IosDeviceBackend | None = None,
        wda_backend: IosWdaBackend | None = None,
        tracker: SnapshotTracker | None = None,
        lock_dir: Path | str | None = None,
        state_dir: Path | str | None = None,
        verify_before_tap: bool = True,
        allow_unverified_port: bool = False,
    ) -> None:
        if not udid or not udid.strip():
            raise ValueError("udid must be non-empty")
        self.device_id = udid.strip()
        self.port = int(port)
        self.timeout = float(timeout)
        self.lock_dir = lock_dir
        self.state_dir = state_dir
        self.verify_before_tap = bool(verify_before_tap)
        self.allow_unverified_port = bool(allow_unverified_port)
        self._connected = False
        self._dev = device_backend or IosDeviceBackend(self.device_id, command_timeout=self.timeout)
        self._wda = wda_backend or IosWdaBackend(
            self.device_id,
            host="127.0.0.1",
            port=self.port,
            timeout=self.timeout,
            wda_bundle_id=wda_bundle_id,
            signing_expires_at=signing_expires_at,
            state_dir=state_dir,
        )
        if tracker is not None:
            if (
                tracker.platform.strip().lower() != self.platform
                or tracker.device_id.strip() != self.device_id
            ):
                raise ValueError(
                    f"Tracker mismatch: expected ios:{self.device_id}, got {tracker.platform}:{tracker.device_id}"
                )
            self.tracker = tracker
        else:
            self.tracker = SnapshotTracker(device_id=self.device_id, platform="ios")

    def _ensure_connected(self) -> None:
        if not self._connected:
            self.connect()

    def _verify_wda_matches_device(self, status_val: dict[str, Any]) -> None:
        raw_udid = status_val.get("udid") or status_val.get("device_udid")
        if not raw_udid and isinstance(status_val.get("device"), dict):
            raw_udid = status_val["device"].get("udid")
        status_udid = str(raw_udid or "").strip()
        if status_udid and status_udid != self.device_id:
            raise PortOwnershipError(
                f"WDA port {self.port} reports UDID {status_udid}, expected {self.device_id}"
            )
        status_matches = bool(status_udid and status_udid == self.device_id)
        verify_port_owner(
            self.port,
            self.device_id,
            require_owner=(not status_matches and not self.allow_unverified_port),
            port_is_live=True,
            state_dir=self.state_dir,
        )
        os_info = status_val.get("os")
        wda_ver = str(os_info.get("version") or "").strip() if isinstance(os_info, dict) else ""
        if wda_ver:
            dev_ver = str(self._dev.lockdown_info().get("ProductVersion") or "").strip()
            if dev_ver and dev_ver != wda_ver:
                raise PortOwnershipError(
                    f"WDA port {self.port} reports iOS {wda_ver}, expected {dev_ver} for UDID {self.device_id}"
                )

    def connect(self) -> None:
        verify_port_owner(self.port, self.device_id, state_dir=self.state_dir)
        st = self._wda.status()
        val = st.get("value") if isinstance(st.get("value"), dict) else st
        if not (isinstance(val, dict) and val.get("ready")):
            raise IosWdaError("WDA /status is not ready on loopback port")
        self._verify_wda_matches_device(val)
        self._wda.ensure_session()
        self._connected = True

    def health_check(self) -> dict[str, Any]:
        dev_hc = self._dev.health_check()
        wda_hc = self._wda.health_check()
        return {
            "ok": bool(dev_hc.get("ok") and wda_hc.get("ok")),
            "platform": "ios",
            "device_id": self.device_id,
            "device": dev_hc,
            "wda": wda_hc,
        }

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "backend": "ios_device+wda",
            "ui_tree": "verified",
            "screenshot": "verified",
            "som_overlay": "verified",
            "tap": "verified",
            "long_press": "verified",
            "swipe": "verified",
            "type_text": "verified",
            "press_key": "verified",
            "app_launch": "verified",
            "list_apps": "verified",
            "back": "unsupported",
            "system_shell": "unsupported",
        }

    def get_foreground_app(self) -> str:
        self._ensure_connected()
        return str(self._wda.active_app_info().get("bundleId") or "")

    def observe(
        self,
        mode: ObserveMode = "compact",
        *,
        interactive_only: bool = False,
    ) -> tuple[UISnapshot, str]:
        self._ensure_connected()
        w, h = self._wda.window_size()
        orientation = "landscape" if w > h else "portrait"
        fg = self.get_foreground_app()
        xml = self._wda.source_xml()
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        return self.tracker.capture(
            xml,
            foreground_app=fg,
            orientation=orientation,
            screen_size=(w, h),
            lease_epoch=epoch,
            mode=mode,
            interactive_only=interactive_only,
        )

    def screenshot(self) -> bytes:
        self._ensure_connected()
        return self._wda.screenshot_bytes()

    def _verify_live_before_tap(
        self,
        expected_snap: UISnapshot,
        *,
        ref: str | None = None,
        point: tuple[int, int] | None = None,
    ) -> None:
        fg = str(self._wda.active_app_info().get("bundleId") or "")
        xml = self._wda.source_xml()
        live_snap = parse_ui_xml(
            xml,
            platform=self.platform,
            device_id=self.device_id,
            snapshot_id="__live_pre_tap__",
            generation=expected_snap.generation,
            foreground_app=fg or expected_snap.foreground_app,
            orientation=expected_snap.orientation,
            screen_size=expected_snap.screen_size,
            lease_epoch=expected_snap.lease_epoch,
        )
        try:
            verify_element_still_valid(expected_snap, live_snap, ref=ref, point=point)
        except StaleSnapshotError:
            self.tracker.bump_generation("live_ui_changed")
            raise

    def _run_mutating(
        self,
        action: str,
        fn: Callable[[], Any],
        detail: dict[str, Any],
        *,
        bump_on_success: bool = False,
    ) -> ActionResult:
        t0 = time.perf_counter()
        try:
            fn()
            if bump_on_success:
                self.tracker.bump_generation(action)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if _is_uncertain_error(exc):
                self.tracker.bump_generation("needs_review")
                return ActionResult(
                    ok=False,
                    state="NEEDS_REVIEW",
                    action=action,
                    ms=ms,
                    detail=detail,
                    error=str(exc),
                )
            raise
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return ActionResult(ok=True, state="SUCCESS", action=action, ms=ms, detail=detail)

    def tap(self, ref: str, snapshot_id: str, *, verify: bool | None = None) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        if ref not in snap.by_ref:
            raise ElementNotFoundError(f"Element ref {ref!r} not found in snapshot {snapshot_id!r}")
        cx, cy = snap.by_ref[ref].center
        self._ensure_connected()
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, ref=ref)
        return self._run_mutating(
            "tap",
            lambda: self._wda.tap(cx, cy),
            {"ref": ref, "x": cx, "y": cy, "snapshot_id": snapshot_id},
        )

    def long_press(
        self,
        ref: str,
        snapshot_id: str,
        duration_ms: int = 800,
        *,
        verify: bool | None = None,
    ) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        if ref not in snap.by_ref:
            raise ElementNotFoundError(f"Element ref {ref!r} not found in snapshot {snapshot_id!r}")
        cx, cy = snap.by_ref[ref].center
        self._ensure_connected()
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, ref=ref)
        return self._run_mutating(
            "long_press",
            lambda: self._wda.long_press(cx, cy, duration_ms=duration_ms),
            {"ref": ref, "x": cx, "y": cy, "duration_ms": duration_ms, "snapshot_id": snapshot_id},
        )

    def tap_xy(self, x: int, y: int, snapshot_id: str, *, verify: bool | None = None) -> ActionResult:
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        snap = self.tracker.validate_snapshot(
            snapshot_id,
            expected_platform=self.platform,
            expected_device_id=self.device_id,
            expected_lease_epoch=epoch,
        )
        px, py = int(x), int(y)
        self._ensure_connected()
        do_verify = self.verify_before_tap if verify is None else bool(verify)
        if do_verify:
            self._verify_live_before_tap(snap, point=(px, py))
        return self._run_mutating(
            "tap_xy",
            lambda: self._wda.tap(px, py),
            {"x": px, "y": py, "snapshot_id": snapshot_id},
        )

    def swipe_xy(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> ActionResult:
        self._ensure_connected()
        ix1, iy1, ix2, iy2 = int(x1), int(y1), int(x2), int(y2)
        return self._run_mutating(
            "swipe_xy",
            lambda: self._wda.swipe(ix1, iy1, ix2, iy2, duration_ms=duration_ms),
            {"from": [ix1, iy1], "to": [ix2, iy2]},
        )

    def swipe(
        self,
        direction: SwipeDirection,
        distance: float = 0.5,
        duration_ms: int = 300,
    ) -> ActionResult:
        self._ensure_connected()
        if self.tracker.latest and self.tracker.latest.screen_size != (0, 0):
            w, h = self.tracker.latest.screen_size
        else:
            w, h = self._wda.window_size()
        x1, y1, x2, y2 = _swipe_coords(w, h, direction, distance)
        return self._run_mutating(
            "swipe",
            lambda: self._wda.swipe(x1, y1, x2, y2, duration_ms=duration_ms),
            {"direction": direction, "from": [x1, y1], "to": [x2, y2]},
        )

    def _find_focused_input(self) -> str | None:
        candidates: list[str] = []
        for cls_name in (
            "XCUIElementTypeSearchField",
            "XCUIElementTypeTextField",
            "XCUIElementTypeSecureTextField",
            "XCUIElementTypeTextView",
        ):
            for eid in self._wda.find_elements("class name", cls_name):
                candidates.append(eid)
                try:
                    if str(self._wda.element_attribute(eid, "hasKeyboardFocus")).lower() == "true":
                        return eid
                except Exception:
                    pass
        return candidates[0] if candidates else None

    def type_text(self, text: str, clear: bool = False) -> ActionResult:
        self._ensure_connected()

        def _type() -> None:
            eid = self._find_focused_input()
            if eid is not None:
                if clear:
                    self._wda.element_clear(eid)
                self._wda.element_send_keys(eid, text)
            else:
                self._wda.type_text(text)

        return self._run_mutating("type_text", _type, {"len": len(text), "clear": clear})

    def press_key(self, key: str) -> ActionResult:
        norm = key.strip().lower()
        if norm == "back":
            raise UnsupportedActionError("iOS does not support a global hardware Back button")
        self._ensure_connected()
        if norm == "home":
            return self.home()
        if norm in {"volume_up", "volumeup"}:
            return self._run_mutating(
                "press_key",
                lambda: self._wda.press_button("volumeUp"),
                {"key": "volume_up"},
            )
        if norm in {"volume_down", "volumedown"}:
            return self._run_mutating(
                "press_key",
                lambda: self._wda.press_button("volumeDown"),
                {"key": "volume_down"},
            )
        if norm in {"enter", "return"}:
            return self._run_mutating(
                "press_key",
                lambda: self._wda.type_text("\n"),
                {"key": "enter"},
                bump_on_success=True,
            )
        if norm in {"delete", "backspace"}:
            return self._run_mutating(
                "press_key",
                lambda: self._wda.type_text("\b"),
                {"key": "delete"},
            )
        raise UnsupportedActionError(f"Unsupported iOS key {key!r}")

    def launch_app(self, app_id: str) -> ActionResult:
        bid = app_id.strip()
        self._ensure_connected()
        return self._run_mutating(
            "launch_app",
            lambda: self._wda.activate_app(bid),
            {"app_id": bid},
            bump_on_success=True,
        )

    def stop_app(self, app_id: str) -> ActionResult:
        bid = app_id.strip()
        self._ensure_connected()
        return self._run_mutating(
            "stop_app",
            lambda: self._wda.terminate_app(bid),
            {"app_id": bid},
            bump_on_success=True,
        )

    def open_url(self, url: str, *, app_id: str | None = None) -> ActionResult:
        _ = app_id
        clean = url.strip()
        if not clean:
            raise InvalidArgsError("url must be non-empty")
        self._ensure_connected()
        return self._run_mutating(
            "open_url",
            lambda: self._wda.open_url(clean),
            {"url": clean},
            bump_on_success=True,
        )

    def list_apps(self) -> list[dict[str, Any]]:
        raw = self._dev.apps_list()
        apps: list[dict[str, Any]] = []
        for bid, meta in sorted(raw.items()):
            name = meta.get("CFBundleDisplayName") or meta.get("CFBundleName") if isinstance(meta, dict) else None
            apps.append({"app_id": str(bid), "name": str(name) if name else ""})
        return apps

    def home(self) -> ActionResult:
        self._ensure_connected()
        return self._run_mutating(
            "home",
            lambda: self._wda.homescreen(),
            {},
            bump_on_success=True,
        )

    def back(self) -> ActionResult:
        raise UnsupportedActionError(
            "iOS has no global Back action; tap an in-app navigation button or swipe from the left edge"
        )

    def dump_logcat(self, *, lines: int = 1000, clear: bool = False) -> str:
        _ = (lines, clear)
        raise UnsupportedActionError("Android logcat is not supported on iOS devices")

    def close(self) -> None:
        self._wda.close()
        self._connected = False
