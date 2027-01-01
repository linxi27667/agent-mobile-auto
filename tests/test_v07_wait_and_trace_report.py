"""Comprehensive tests for v0.7.0 UI stability wait engine and zero-CDN HTML trace reporter."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from agent_mobile_auto import cli
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.engine import execute_batch
from agent_mobile_auto.errors import (
    CrashAbortError,
    ErrorCode,
    PreemptionError,
    WaitTimeoutError,
)
from agent_mobile_auto.guards import InteractionGuard, PhaseJournal
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.snapshot import UIElement, UISnapshot
from agent_mobile_auto.trace import (
    TRACE_REPORT_SCHEMA_VERSION,
    compile_trace_report,
    load_trace_events,
    render_trace_report_html,
    summarize_trace,
)
from agent_mobile_auto.wait import wait_stable, wait_until
from tests.test_adapters_and_batch import FakeAndroidDriver


def _make_png(seed: int, size: tuple[int, int] = (120, 120)) -> bytes:
    img = Image.new("RGB", size, ((seed * 37) % 255, (seed * 71) % 255, (seed * 113) % 255))
    draw = ImageDraw.Draw(img)
    # Draw distinct geometric patterns so perceptual dHash varies sharply across different seeds
    if seed % 2 == 0:
        draw.rectangle([10, 10, 55, 110], fill=(240, 240, 240))
    else:
        draw.rectangle([60, 10, 110, 110], fill=(20, 20, 20))
    draw.rectangle([0, (seed * 19) % 80, 120, ((seed * 19) % 80) + 25], fill=(250, 180, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_snapshot(
    snap_id: str,
    elements: list[tuple[str, str, str, tuple[int, int, int, int]]],
    *,
    app: str = "com.example.app",
) -> UISnapshot:
    ui_elems = [
        UIElement(
            ref=f"e{i:02d}",
            role=role,
            label=label,
            resource_id=rid,
            bounds=bounds,
            flags=("clickable",),
            semantic_key=(rid, role, label, 0),
        )
        for i, (role, label, rid, bounds) in enumerate(elements, 1)
    ]
    return UISnapshot(
        device_id="DEV-V07",
        platform="android",
        snapshot_id=snap_id,
        generation=1,
        captured_at="2027-01-01T00:00:00Z",
        foreground_app=app,
        orientation="portrait",
        screen_size=(1080, 1920),
        elements=ui_elems,
    )


class _VirtualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


class _FakeGuardProbe:
    def __init__(self, *, app: str = "com.example.app", touches: int = 0, in_call: bool = False) -> None:
        self._app = app
        self._touches = touches
        self._in_call = in_call

    def touch_count(self) -> int:
        return self._touches

    def in_call(self) -> bool:
        return self._in_call

    def focus(self) -> tuple[str, str]:
        return (self._app, ".MainActivity")

    def wait(self, _s: float) -> None:
        pass


def test_wait_stable_settles_with_debounce_and_frame_dhash() -> None:
    clk = _VirtualClock()
    s_loading = _make_snapshot("s1", [("Text", "Loading...", "id/status", (0, 0, 200, 50))])
    s_ready = _make_snapshot("s2", [("Button", "Continue", "id/go", (100, 500, 400, 620))])

    # First 2 snapshots mutate; next 4 snapshots are identical
    snaps = iter([s_loading, s_ready, s_ready, s_ready, s_ready, s_ready])
    # First 3 frames animate; final 3 frames settle to the same image
    frame_a = _make_png(1)
    frame_b = _make_png(2)
    frame_c = _make_png(4)
    frames = iter([frame_a, frame_b, frame_c, frame_c, frame_c, frame_c])

    res = wait_stable(
        observe_fn=lambda: next(snaps),
        screenshot_fn=lambda: next(frames),
        check_frame=True,
        frame_threshold=1,
        stable_ms=500.0,
        interval_s=0.25,
        timeout_s=5.0,
        clock=clk,
        sleep_fn=clk.sleep,
    )
    assert res.stable is True
    assert res.consecutive_stable >= 3
    assert res.samples == 5
    assert res.last_frame_distance == 0
    assert res.frame_dhash is not None and len(res.frame_dhash) == 16
    assert res.elapsed_ms >= 500.0


def test_wait_stable_tolerates_bounds_jitter_and_times_out_when_noisy() -> None:
    clk = _VirtualClock()
    s1 = _make_snapshot("s1", [("Button", "Play", "id/play", (100, 200, 300, 260))])
    s2 = _make_snapshot("s2", [("Button", "Play", "id/play", (101, 200, 301, 260))])
    s3 = _make_snapshot("s3", [("Button", "Play", "id/play", (100, 201, 300, 261))])
    seq = iter([s1, s2, s3, s2])

    settled = wait_stable(
        observe_fn=lambda: next(seq),
        stable_ms=300.0,
        interval_s=0.2,
        ignore_bounds_jitter_px=2,
        timeout_s=3.0,
        clock=clk,
        sleep_fn=clk.sleep,
    )
    assert settled.stable is True

    # Without jitter tolerance, continuously changing snapshots must raise WaitTimeoutError
    clk2 = _VirtualClock()
    counter = {"n": 0}

    def noisy_obs() -> UISnapshot:
        counter["n"] += 1
        return _make_snapshot(f"n{counter['n']}", [("Text", f"tick-{counter['n']}", "id/t", (0, 0, 100, 40))])

    with pytest.raises(WaitTimeoutError):
        wait_stable(
            observe_fn=noisy_obs,
            stable_ms=400.0,
            interval_s=0.2,
            timeout_s=0.8,
            clock=clk2,
            sleep_fn=clk2.sleep,
        )


def test_wait_stable_respects_interaction_guard_preemption_and_logcat_crash_abort() -> None:
    clk = _VirtualClock()
    probe = _FakeGuardProbe(app="com.example.app", touches=0)
    guard = InteractionGuard(probe, deadline=clk() + 20.0, clock=clk)
    s_dyn = [
        _make_snapshot("s1", [("Text", "A", "id/a", (0, 0, 10, 10))]),
        _make_snapshot("s2", [("Text", "B", "id/b", (0, 0, 10, 10))]),
    ]
    calls = {"n": 0}

    def obs_then_touch() -> UISnapshot:
        idx = calls["n"]
        calls["n"] += 1
        if idx == 1:
            probe._touches += 1
        return s_dyn[min(idx, 1)]

    with pytest.raises(PreemptionError) as exc_info:
        wait_stable(
            observe_fn=obs_then_touch,
            guard=guard,
            expected_app="com.example.app",
            stable_ms=500.0,
            interval_s=0.2,
            timeout_s=5.0,
            clock=clk,
            sleep_fn=clk.sleep,
        )
    assert exc_info.value.code == ErrorCode.USER_TOUCH_ABORT

    # Android Logcat ANR/FATAL crash aborts immediately with CRASH_ABORT
    clk2 = _VirtualClock()
    logs = iter(
        [
            "01-01 10:00:00.000  1000  1000 I ActivityTaskManager: Displayed com.example.app/.MainActivity",
            (
                "01-01 10:00:01.000  1234  1234 E AndroidRuntime: FATAL EXCEPTION: main\n"
                "01-01 10:00:01.001  1234  1234 E AndroidRuntime: Process: com.example.app, PID: 1234\n"
                "01-01 10:00:01.002  1234  1234 E AndroidRuntime: java.lang.NullPointerException"
            ),
        ]
    )
    with pytest.raises(CrashAbortError) as crash_exc:
        wait_stable(
            observe_fn=lambda: _make_snapshot("c1", [("Text", "x", "id/x", (0, 0, 10, 10))]),
            abort_on_crash=True,
            crash_package="com.example.app",
            logcat_fn=lambda: next(logs),
            stable_ms=500.0,
            interval_s=0.25,
            timeout_s=5.0,
            clock=clk2,
            sleep_fn=clk2.sleep,
        )
    assert crash_exc.value.code == ErrorCode.CRASH_ABORT
    assert crash_exc.value.details["fatal_count"] == 1


def test_wait_until_composable_predicate_assertions_and_settle() -> None:
    clk = _VirtualClock()
    s1 = _make_snapshot("u1", [("Text", "Syncing", "id/state", (0, 0, 200, 40))])
    s2 = _make_snapshot("u2", [("Text", "Ready", "id/state", (0, 0, 200, 40)), ("Button", "Save", "id/save", (0, 80, 200, 140))])
    snaps = iter([s1, s2, s2, s2])

    res = wait_until(
        observe_fn=lambda: next(snaps),
        assertions=[
            {"type": "text_exists", "text": "Ready"},
            {"type": "id_exists", "resource_id": "id/save"},
        ],
        settle_ms=300.0,
        interval_s=0.2,
        timeout_s=5.0,
        clock=clk,
        sleep_fn=clk.sleep,
    )
    assert res.stable is True
    assert res.condition_matched is True
    assert res.samples == 4


def test_trace_report_compiles_phase_journal_trace_screenshots_zero_cdn_and_xss_safe(tmp_path: Path) -> None:
    # 1. Create a real PhaseJournal
    journal = PhaseJournal("attempt_v07_audit", root=tmp_path)
    journal.write("started", 0)
    journal.write("filled", 0)
    journal.write("cleared", 0, code="USER_TOUCH_ABORT")

    # 2. Save a real screenshot PNG
    shot_path = tmp_path / "step1.png"
    shot_path.write_bytes(_make_png(7, (160, 160)))

    # 3. Create a JSONL action trace with diff highlights, screenshot, XSS payload, and sensitive token
    trace_file = tmp_path / "mobile_run.jsonl"
    secret_val = "SuperSecret" + "MobilePass99"
    records = [
        {
            "action": "observe",
            "ts": 1700000000.1,
            "ms": 42.5,
            "ok": True,
            "screenshot_path": str(shot_path),
            "detail": {"url": "https://api.example.test/v1?token=leakMe123&p=1", "password": secret_val},
        },
        {
            "action": "tap </script><img src=x onerror=alert(1)>",
            "ts": 1700000000.5,
            "ms": 118.0,
            "ok": True,
            "diff": {
                "changed": True,
                "added_count": 2,
                "removed_count": 1,
                "changed_count": 1,
                "added": [{"ref": "e05", "label": "Confirm"}],
            },
            "frame_diff": {"changed": True, "hamming_distance": 9},
        },
        {
            "action": "wait_stable",
            "ts": 1700000001.2,
            "ms": 210.0,
            "ok": False,
            "error_code": "CRASH_ABORT",
            "error": "FATAL EXCEPTION in com.example.app",
        },
    ]
    trace_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    out_html = tmp_path / "audit.html"
    compiled = compile_trace_report(
        trace_file,
        journal_path=journal.path,
        out_path=out_html,
        title="Audit <script>evil()</script> Timeline",
    )
    assert compiled["out_path"] == str(out_html.resolve())
    assert compiled["summary"]["schema_version"] == TRACE_REPORT_SCHEMA_VERSION
    assert compiled["summary"]["action_count"] == 3
    assert compiled["summary"]["phase_count"] == 3
    assert compiled["summary"]["crash_count"] == 1
    assert compiled["summary"]["preempted_count"] == 1
    assert compiled["summary"]["journal_phase"] == "filled_cleared"
    assert compiled["summary"]["screenshots_embedded"] == 1
    assert compiled["summary"]["diff_events"] == 1

    html_text = out_html.read_text(encoding="utf-8")
    # Zero-CDN checks
    assert not re.search(r"<script[^>]+src\s*=", html_text, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href\s*=\s*['\"]https?:", html_text, re.IGNORECASE)
    assert "fonts.googleapis.com" not in html_text
    assert "cdn.jsdelivr.net" not in html_text
    # XSS & Secret scrubbing checks
    assert "<script>evil()</script>" not in html_text
    assert "</script><img" not in html_text
    assert secret_val not in html_text
    assert "leakMe123" not in html_text
    # Embedded screenshot data URI present
    assert "data:image/png;base64," in html_text

    # Standalone load + summarize + render also work on PhaseJournal alone
    j_events, j_invalid = load_trace_events(journal.path)
    assert not j_invalid
    j_sum = summarize_trace(j_events)
    assert j_sum["phase_count"] == 3
    assert "Zero-CDN Audit Report" in render_trace_report_html(j_events)


def test_cli_mcp_batch_and_runner_wire_wait_stable_and_trace_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    drv = FakeAndroidDriver("SER-V07")

    def fake_make_adapter(
        platform: str,
        device_id: str,
        *,
        tracker: Any = None,
        lock_dir: Any = None,
        verify_before_tap: bool = True,
        **_kw: Any,
    ) -> AndroidAdapter:
        return AndroidAdapter(
            device_id,
            backend_factory=lambda _s, _t: drv,
            tracker=tracker,
            lock_dir=lock_dir,
            verify_before_tap=verify_before_tap,
        )

    monkeypatch.setattr(cli, "make_adapter", fake_make_adapter)
    monkeypatch.setattr("agent_mobile_auto.mcp_server.make_adapter", fake_make_adapter)

    # 1. CLI wait-stable
    rc = cli.main(
        [
            "wait-stable",
            "--platform",
            "android",
            "--device",
            "SER-V07",
            "--stable-ms",
            "20",
            "--interval",
            "0.01",
            "--timeout",
            "3.0",
            "--check-frame",
            "--state",
            str(tmp_path / "state.json"),
            "--lock-dir",
            str(tmp_path),
            "--no-daemon",
        ]
    )
    assert rc == 0
    ws_env = json.loads(capsys.readouterr().out)
    assert ws_env["ok"] is True
    assert ws_env["data"]["stable"] is True
    assert ws_env["data"]["frame_dhash"] is not None

    # 2. Batch & Code-First Runner wait_stable
    adapter = fake_make_adapter("android", "SER-V07", lock_dir=tmp_path)
    adapter.connect()
    batch_out = execute_batch(
        adapter,
        [
            {"action": "wait_stable", "stable_ms": 10, "interval_s": 0.01, "timeout_s": 2.0},
            {"action": "wait_until", "text": "Submit", "settle_ms": 10, "interval_s": 0.01, "timeout_s": 2.0},
        ],
    )
    assert batch_out["ok"] is True
    assert batch_out["phase"] == "untouched"

    run_out = run_code(
        adapter,
        "snap = mobile.wait_stable(stable_ms=10, interval_s=0.01, timeout_s=2.0)\nresult = {'app': snap.foreground_app}",
    )
    assert run_out["ok"] is True
    assert run_out["trace"][0]["action"] == "wait_stable"

    # 3. CLI trace-report
    trace_file = tmp_path / "cli_trace.json"
    trace_file.write_text(json.dumps(batch_out), encoding="utf-8")
    out_html = tmp_path / "cli_report.html"
    rc2 = cli.main(["trace-report", str(trace_file), "--out", str(out_html)])
    assert rc2 == 0
    tr_env = json.loads(capsys.readouterr().out)
    assert tr_env["ok"] is True
    assert tr_env["data"]["summary"]["total"] == 2
    assert out_html.is_file()

    # 4. MCP mobile_wait_stable + mobile_trace_report
    server = MobileMcpServer(lock_dir=tmp_path / "mcp-locks", state_dir=tmp_path / "mcp-state")
    mcp_ws = server.call_tool(
        "mobile_wait_stable",
        {
            "platform": "android",
            "device": "SER-V07",
            "stable_ms": 10,
            "interval_s": 0.01,
            "timeout_s": 2.0,
        },
    )
    assert mcp_ws["isError"] is False
    mcp_ws_body = json.loads(mcp_ws["content"][0]["text"])
    assert mcp_ws_body["data"]["stable"] is True

    mcp_tr = server.call_tool(
        "mobile_trace_report",
        {
            "trace_path": str(trace_file),
            "write_file": False,
            "include_html": True,
        },
    )
    assert mcp_tr["isError"] is False
    mcp_tr_body = json.loads(mcp_tr["content"][0]["text"])
    assert mcp_tr_body["data"]["summary"]["total"] == 2
    assert "Zero-CDN Audit Report" in mcp_tr_body["data"]["html"]
