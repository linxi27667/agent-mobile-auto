"""Deterministic UI stability and predicate wait engine (v0.7.0).

Replaces fragile fixed ``sleep()`` calls with composable settlement waits:
- Waits until consecutive UI snapshots (and optional perceptual frame dHashes)
  remain unchanged across a configurable debounce window (``stable_ms``).
- Composes with ``wait_until(...)`` predicates, deterministic UI assertions, or
  selector queries with optional post-match settle debouncing.
- Respects ``InteractionGuard`` human-in-the-loop preemption on every poll cycle.
- Optionally monitors Android Logcat and aborts immediately with ``CrashAbortError``
  on ``FATAL EXCEPTION``, ``ANR``, native ``SIGSEGV``/``SIGABRT``, or ``OutOfMemoryError``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions
from agent_mobile_auto.errors import (
    CrashAbortError,
    InvalidArgsError,
    WaitTimeoutError,
)
from agent_mobile_auto.guards import InteractionGuard
from agent_mobile_auto.logcat_audit import audit_logcat
from agent_mobile_auto.snapshot import UISnapshot
from agent_mobile_auto.som import frame_dhash, frame_hamming_distance


@dataclass
class StabilityResult:
    """Structured outcome returned by ``wait_stable`` and ``wait_until``."""

    stable: bool
    snapshot: UISnapshot
    samples: int
    consecutive_stable: int
    elapsed_ms: float
    frame_dhash: str | None = None
    last_frame_distance: int | None = None
    last_diff: dict[str, Any] | None = None
    condition_matched: bool = True

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stable": self.stable,
            "condition_matched": self.condition_matched,
            "snapshot_id": self.snapshot.snapshot_id,
            "generation": self.snapshot.generation,
            "foreground_app": self.snapshot.foreground_app,
            "element_count": len(self.snapshot.elements),
            "samples": self.samples,
            "consecutive_stable": self.consecutive_stable,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }
        if self.frame_dhash is not None:
            payload["frame_dhash"] = self.frame_dhash
        if self.last_frame_distance is not None:
            payload["last_frame_distance"] = self.last_frame_distance
        if self.last_diff is not None:
            payload["last_diff_counts"] = self.last_diff.get("counts")
        return payload


def _diff_is_settled(diff: dict[str, Any], *, ignore_bounds_jitter_px: int = 0) -> bool:
    if not diff.get("changed", False):
        return True
    if ignore_bounds_jitter_px <= 0:
        return False
    if diff.get("app_changed") or diff.get("orientation_changed"):
        return False
    if diff.get("added_count", 0) > 0 or diff.get("removed_count", 0) > 0:
        return False
    for mod in diff.get("modified", []):
        changes = mod.get("changes", {})
        if set(changes.keys()) != {"bounds"}:
            return False
        before_b = changes["bounds"].get("before") or []
        after_b = changes["bounds"].get("after") or []
        if len(before_b) != 4 or len(after_b) != 4:
            return False
        if any(abs(int(a) - int(b)) > ignore_bounds_jitter_px for a, b in zip(after_b, before_b, strict=True)):
            return False
    return True


def _check_logcat_crash(
    *,
    adapter: Any | None,
    logcat_fn: Callable[[], str] | None,
    crash_package: str | None,
    logcat_lines: int,
) -> None:
    raw_log: str | None = None
    if logcat_fn is not None:
        raw_log = logcat_fn()
    elif adapter is not None and getattr(adapter, "platform", None) == "android":
        dump_fn = getattr(adapter, "dump_logcat", None)
        if callable(dump_fn):
            raw_log = str(dump_fn(lines=logcat_lines, clear=False))
    if not raw_log:
        return
    audit = audit_logcat(raw_log, package=crash_package, fail_on_strict_mode=False)
    if not audit["passed"]:
        incidents = audit["incidents"]
        first = incidents[0] if incidents else {}
        summary = (
            f"fatal={audit['fatal_count']}, anr={audit['anr_count']}, "
            f"native_crash={audit['native_crash_count']}, oom={audit['oom_count']}"
        )
        raise CrashAbortError(
            f"Android crash/ANR detected while waiting ({summary}): {first.get('message', '')}",
            details={
                "package_filter": crash_package,
                "fatal_count": audit["fatal_count"],
                "anr_count": audit["anr_count"],
                "native_crash_count": audit["native_crash_count"],
                "oom_count": audit["oom_count"],
                "incidents": incidents[:10],
            },
        )


def _sample_snapshot(
    adapter: Any | None,
    observe_fn: Callable[[], UISnapshot] | None,
) -> UISnapshot:
    if observe_fn is not None:
        return observe_fn()
    if adapter is None:
        raise InvalidArgsError("wait_stable / wait_until requires an adapter or observe_fn")
    snap, _ = adapter.observe(mode="full")
    return snap


def _sample_frame_hash(
    adapter: Any | None,
    screenshot_fn: Callable[[], bytes] | None,
) -> int:
    if screenshot_fn is not None:
        raw = screenshot_fn()
    elif adapter is not None:
        raw = adapter.screenshot()
    else:
        raise InvalidArgsError("check_frame=True requires an adapter or screenshot_fn")
    return frame_dhash(raw)


def wait_stable(
    adapter: Any | None = None,
    *,
    stable_ms: float = 600.0,
    min_stable_samples: int = 2,
    timeout_s: float = 10.0,
    interval_s: float = 0.25,
    check_frame: bool = False,
    frame_threshold: int = 2,
    ignore_bounds_jitter_px: int = 0,
    expected_app: str | None = None,
    guard: InteractionGuard | None = None,
    abort_on_crash: bool = False,
    crash_package: str | None = None,
    logcat_lines: int = 200,
    observe_fn: Callable[[], UISnapshot] | None = None,
    screenshot_fn: Callable[[], bytes] | None = None,
    logcat_fn: Callable[[], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> StabilityResult:
    """Wait deterministically until consecutive UI snapshots (and optional frame dHash) settle.

    Respects ``InteractionGuard`` human preemption and optional Android Logcat crash/ANR triggers
    on every polling cycle so flows never hang on crashed apps or fight a live user.
    """
    if float(stable_ms) < 0:
        raise InvalidArgsError("stable_ms must be >= 0")
    if int(min_stable_samples) < 2:
        raise InvalidArgsError("min_stable_samples must be >= 2")
    if float(timeout_s) <= 0:
        raise InvalidArgsError("timeout_s must be > 0")
    if float(interval_s) < 0:
        raise InvalidArgsError("interval_s must be >= 0")
    if int(frame_threshold) < 0:
        raise InvalidArgsError("frame_threshold must be >= 0")
    if int(ignore_bounds_jitter_px) < 0:
        raise InvalidArgsError("ignore_bounds_jitter_px must be >= 0")

    started = clock()
    deadline = started + float(timeout_s)
    prev_snap: UISnapshot | None = None
    prev_hash: int | None = None
    prev_sample_t: float | None = None
    stable_since: float | None = None
    consecutive = 0
    samples = 0
    last_diff: dict[str, Any] | None = None
    last_dist: int | None = None

    while True:
        if guard is not None:
            guard.check(expected_app)
        if abort_on_crash or logcat_fn is not None:
            _check_logcat_crash(
                adapter=adapter,
                logcat_fn=logcat_fn,
                crash_package=crash_package or expected_app,
                logcat_lines=int(logcat_lines),
            )

        snap = _sample_snapshot(adapter, observe_fn)
        curr_hash = _sample_frame_hash(adapter, screenshot_fn) if check_frame else None
        now = clock()
        samples += 1

        app_ok = (not expected_app) or (snap.foreground_app == expected_app)
        if prev_snap is None:
            consecutive = 1 if app_ok else 0
            stable_since = None
        else:
            last_diff = diff_snapshots(prev_snap, snap)
            ui_ok = _diff_is_settled(last_diff, ignore_bounds_jitter_px=int(ignore_bounds_jitter_px))
            frame_ok = True
            if check_frame and prev_hash is not None and curr_hash is not None:
                last_dist = frame_hamming_distance(prev_hash, curr_hash)
                frame_ok = last_dist <= int(frame_threshold)

            if app_ok and ui_ok and frame_ok:
                if stable_since is None:
                    stable_since = prev_sample_t if prev_sample_t is not None else now
                    consecutive = 2
                else:
                    consecutive += 1
                settled_ms = (now - stable_since) * 1000.0
                if consecutive >= int(min_stable_samples) and settled_ms >= float(stable_ms):
                    return StabilityResult(
                        stable=True,
                        snapshot=snap,
                        samples=samples,
                        consecutive_stable=consecutive,
                        elapsed_ms=(now - started) * 1000.0,
                        frame_dhash=(f"{curr_hash:016x}" if curr_hash is not None else None),
                        last_frame_distance=last_dist,
                        last_diff=last_diff,
                        condition_matched=True,
                    )
            else:
                stable_since = None
                consecutive = 1 if app_ok else 0

        prev_snap = snap
        prev_hash = curr_hash
        prev_sample_t = now

        if now >= deadline:
            raise WaitTimeoutError(
                f"UI did not stabilize within {timeout_s:.2f}s "
                f"(samples={samples}, consecutive={consecutive}, "
                f"foreground_app={snap.foreground_app!r}, last_frame_distance={last_dist})",
                details={
                    "samples": samples,
                    "consecutive_stable": consecutive,
                    "foreground_app": snap.foreground_app,
                    "last_frame_distance": last_dist,
                    "last_diff_counts": last_diff.get("counts") if last_diff else None,
                },
            )
        remaining = deadline - now
        wait_step = min(float(interval_s), max(0.0, remaining))
        if wait_step > 0:
            sleep_fn(wait_step)


def _matches_wait_condition(
    snap: UISnapshot,
    *,
    predicate: Callable[[UISnapshot], bool] | None,
    assertions: list[dict[str, Any]] | None,
    text: str | None,
    exact: bool,
    role: str | None,
    resource_id: str | None,
    app: str | None,
    gone: bool,
) -> bool:
    if predicate is not None and not bool(predicate(snap)):
        return False
    if assertions is not None:
        report = evaluate_ui_assertions(snap, assertions)
        if not report["passed"]:
            return False
    if any((text, role, resource_id, app)):
        if app and not any((text, role, resource_id)):
            matched = snap.foreground_app == app
        else:
            app_ok = (not app) or (snap.foreground_app == app)
            hits = (
                snap.find(text=text, exact=exact, role=role, resource_id=resource_id)
                if app_ok
                else []
            )
            matched = bool(hits)
        if gone:
            if matched:
                return False
        else:
            if not matched:
                return False
    return True


def wait_until(
    adapter: Any | None = None,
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
    guard: InteractionGuard | None = None,
    abort_on_crash: bool = False,
    crash_package: str | None = None,
    logcat_lines: int = 200,
    observe_fn: Callable[[], UISnapshot] | None = None,
    screenshot_fn: Callable[[], bytes] | None = None,
    logcat_fn: Callable[[], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> StabilityResult:
    """Wait until a composable UI predicate / assertion / selector matches (and optionally settles).

    Combines condition matching with debounce settlement, ``InteractionGuard`` human preemption,
    and Android Logcat crash/ANR abort triggers.
    """
    has_cond = predicate is not None or assertions is not None or any((text, role, resource_id, app))
    if not has_cond:
        raise InvalidArgsError(
            "wait_until requires predicate, assertions, or at least one selector (text, role, resource_id, app)"
        )
    if float(settle_ms) < 0:
        raise InvalidArgsError("settle_ms must be >= 0")
    if float(timeout_s) <= 0:
        raise InvalidArgsError("timeout_s must be > 0")
    if float(interval_s) < 0:
        raise InvalidArgsError("interval_s must be >= 0")

    started = clock()
    deadline = started + float(timeout_s)
    prev_snap: UISnapshot | None = None
    prev_hash: int | None = None
    prev_sample_t: float | None = None
    stable_since: float | None = None
    consecutive = 0
    samples = 0
    last_diff: dict[str, Any] | None = None
    last_dist: int | None = None
    need_settle = float(settle_ms) > 0.0

    while True:
        if guard is not None:
            guard.check(expected_app)
        if abort_on_crash or logcat_fn is not None:
            _check_logcat_crash(
                adapter=adapter,
                logcat_fn=logcat_fn,
                crash_package=crash_package or expected_app or app,
                logcat_lines=int(logcat_lines),
            )

        snap = _sample_snapshot(adapter, observe_fn)
        curr_hash = _sample_frame_hash(adapter, screenshot_fn) if (check_frame and need_settle) else None
        now = clock()
        samples += 1

        matched = _matches_wait_condition(
            snap,
            predicate=predicate,
            assertions=assertions,
            text=text,
            exact=exact,
            role=role,
            resource_id=resource_id,
            app=app,
            gone=gone,
        )

        if matched and not need_settle:
            return StabilityResult(
                stable=True,
                snapshot=snap,
                samples=samples,
                consecutive_stable=1,
                elapsed_ms=(now - started) * 1000.0,
                condition_matched=True,
            )

        if matched and need_settle:
            if prev_snap is None:
                consecutive = 1
                stable_since = None
            else:
                last_diff = diff_snapshots(prev_snap, snap)
                ui_ok = _diff_is_settled(last_diff, ignore_bounds_jitter_px=int(ignore_bounds_jitter_px))
                frame_ok = True
                if check_frame and prev_hash is not None and curr_hash is not None:
                    last_dist = frame_hamming_distance(prev_hash, curr_hash)
                    frame_ok = last_dist <= int(frame_threshold)
                if ui_ok and frame_ok:
                    if stable_since is None:
                        stable_since = prev_sample_t if prev_sample_t is not None else now
                        consecutive = 2
                    else:
                        consecutive += 1
                    settled_ms = (now - stable_since) * 1000.0
                    if consecutive >= max(2, int(min_stable_samples)) and settled_ms >= float(settle_ms):
                        return StabilityResult(
                            stable=True,
                            snapshot=snap,
                            samples=samples,
                            consecutive_stable=consecutive,
                            elapsed_ms=(now - started) * 1000.0,
                            frame_dhash=(f"{curr_hash:016x}" if curr_hash is not None else None),
                            last_frame_distance=last_dist,
                            last_diff=last_diff,
                            condition_matched=True,
                        )
                else:
                    stable_since = None
                    consecutive = 1
            prev_snap = snap
            prev_hash = curr_hash
            prev_sample_t = now
        else:
            prev_snap = None
            prev_hash = None
            prev_sample_t = None
            stable_since = None
            consecutive = 0

        if now >= deadline:
            raise WaitTimeoutError(
                f"wait_until condition not satisfied within {timeout_s:.2f}s "
                f"(samples={samples}, foreground_app={snap.foreground_app!r})",
                details={
                    "samples": samples,
                    "foreground_app": snap.foreground_app,
                    "settle_ms": settle_ms,
                    "last_frame_distance": last_dist,
                },
            )
        remaining = deadline - now
        wait_step = min(float(interval_s), max(0.0, remaining))
        if wait_step > 0:
            sleep_fn(wait_step)
