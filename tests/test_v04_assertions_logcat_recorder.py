"""Unit and integration tests for v0.4.0: snapshot diffing, UI assertions, logcat audit, and trace compiler."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_mobile_auto import __version__, cli
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.assertions import diff_snapshots, evaluate_ui_assertions
from agent_mobile_auto.engine import execute_batch
from agent_mobile_auto.errors import AssertionFailedError, InvalidArgsError
from agent_mobile_auto.logcat_audit import audit_logcat
from agent_mobile_auto.mcp_server import TOOLS, MobileMcpServer
from agent_mobile_auto.recorder import (
    compile_trace_to_pipeline,
    compile_trace_to_python,
    export_workflow,
)
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.snapshot import parse_ui_xml
from tests.test_adapters_and_batch import FakeAndroidDriver

XML_BEFORE = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node text="Status: Idle" resource-id="com.demo.app:id/status" class="android.widget.TextView" bounds="[40,80][600,150]" enabled="true" clickable="false" />
  <node text="Continue" resource-id="" class="android.widget.Button" bounds="[40,200][400,300]" enabled="true" clickable="true" />
  <node text="Legacy" resource-id="com.demo.app:id/legacy" class="android.widget.Button" bounds="[40,450][300,530]" enabled="true" clickable="true" />
</hierarchy>
"""

XML_AFTER = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node text="Notice Banner" resource-id="com.demo.app:id/banner" class="android.widget.TextView" bounds="[40,20][1000,70]" enabled="true" clickable="false" />
  <node text="Status: Ready" resource-id="com.demo.app:id/status" class="android.widget.TextView" bounds="[40,80][600,150]" enabled="true" clickable="false" />
  <node text="Continue" resource-id="" class="android.widget.Button" bounds="[40,260][400,360]" enabled="true" clickable="true" />
</hierarchy>
"""


def test_version_bumped_to_040() -> None:
    assert tuple(int(p) for p in __version__.split(".")) >= (0, 4, 0)


def test_diff_snapshots_stable_keys_and_unchanged() -> None:
    s_before = parse_ui_xml(
        XML_BEFORE,
        platform="android",
        device_id="DEV-1",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.demo.app",
        screen_size=(1080, 2400),
    )
    s_after = parse_ui_xml(
        XML_AFTER,
        platform="android",
        device_id="DEV-1",
        snapshot_id="snap-1-0002",
        generation=1,
        foreground_app="com.demo.app",
        screen_size=(1080, 2400),
    )

    same = diff_snapshots(s_before, s_before)
    assert same["changed"] is False
    assert same["added_count"] == 0
    assert same["removed_count"] == 0
    assert same["changed_count"] == 0
    assert same["unchanged_count"] == 3

    diff = diff_snapshots(s_before, s_after)
    assert diff["changed"] is True
    assert diff["added_count"] == 1
    assert diff["removed_count"] == 1
    assert diff["changed_count"] == 2
    assert diff["counts"] == {
        "before": 3,
        "after": 3,
        "added": 1,
        "removed": 1,
        "changed": 2,
        "unchanged": 0,
    }
    assert diff["added"][0]["resource_id"] == "com.demo.app:id/banner"
    assert diff["removed"][0]["resource_id"] == "com.demo.app:id/legacy"

    mod_by_key = {item["key"]: item for item in diff["modified"]}
    # Matched by resource_id even though text and ref changed
    assert mod_by_key["id:com.demo.app:id/status"]["changes"]["label"] == {
        "before": "Status: Idle",
        "after": "Status: Ready",
    }
    # Matched by role+text even though ref shifted e02 -> e03 and bounds moved
    assert mod_by_key["role_text:Button:Continue"]["changes"]["bounds"] == {
        "before": [40, 200, 400, 300],
        "after": [40, 260, 400, 360],
    }
    # Matched by ref fallback (e03 -> e04? Wait: e03 in before was 0%, e04 in after is 100%)
    # Verify deterministic repeatability
    assert diff_snapshots(s_before, s_after) == diff


def test_diff_snapshots_ref_fallback_and_dict_coercion() -> None:
    d1 = {
        "snapshot_id": "s1",
        "foreground_app": "com.demo.app",
        "screen_size": [1080, 2400],
        "elements": [
            {"ref": "e01", "role": "Text", "label": "0%", "bounds": [10, 10, 100, 50]},
        ],
    }
    d2 = {
        "snapshot_id": "s2",
        "foreground_app": "com.demo.app",
        "screen_size": [1080, 2400],
        "elements": [
            {"ref": "e01", "role": "Text", "label": "100%", "bounds": [10, 10, 100, 50]},
        ],
    }
    diff = diff_snapshots(d1, d2)
    assert diff["changed"] is True
    assert diff["changed_count"] == 1
    assert diff["modified"][0]["key"] == "ref:e01"
    assert diff["modified"][0]["changes"]["label"] == {"before": "0%", "after": "100%"}


def test_evaluate_ui_assertions_all_types() -> None:
    snap = parse_ui_xml(
        XML_AFTER,
        platform="android",
        device_id="DEV-1",
        snapshot_id="snap-1-0002",
        generation=1,
        foreground_app="com.demo.app",
        screen_size=(1080, 2400),
    )

    ok_res = evaluate_ui_assertions(
        snap,
        [
            {"type": "text_exists", "text": "Status: Ready", "exact": True},
            {"type": "text_absent", "text": "Crash Dialog"},
            {"type": "id_exists", "resource_id": "id/banner"},
            {"type": "role_count_gte", "role": "Text", "count": 2},
            {"type": "bounds_within", "text": "Continue", "bounds": [0, 0, 1080, 2400]},
            {"type": "package_equals", "package": "com.demo.app"},
        ],
    )
    assert ok_res["passed"] is True
    assert ok_res["total"] == 6
    assert ok_res["passed_count"] == 6
    assert ok_res["failed_count"] == 0

    fail_res = evaluate_ui_assertions(
        snap,
        [
            {"type": "text_exists", "text": "Missing Text"},
            {"type": "text_absent", "text": "Notice Banner"},
            {"type": "id_exists", "resource_id": "com.demo.app:id/missing", "exact": True},
            {"type": "role_count_gte", "role": "Button", "count": 5},
            {"type": "bounds_within", "text": "Continue", "bounds": [0, 0, 300, 300]},
            {"type": "package_equals", "package": "com.other.app"},
        ],
    )
    assert fail_res["passed"] is False
    assert fail_res["total"] == 6
    assert fail_res["passed_count"] == 0
    assert fail_res["failed_count"] == 6
    assert all(item["passed"] is False for item in fail_res["results"])

    with pytest.raises(InvalidArgsError):
        evaluate_ui_assertions(snap, [{"type": "unknown_check"}])


def test_audit_logcat_formats_detection_and_package_filter() -> None:
    mixed_log = "\n".join(
        [
            "03-18 14:22:01.100  1234  5678 I ActivityManager: Start proc 2001:com.target.app/u0a123 for activity",
            "03-18 14:22:02.123  2001  2001 E AndroidRuntime: FATAL EXCEPTION: main",
            "03-18 14:22:02.124  2001  2001 E AndroidRuntime: Process: com.target.app, PID: 2001",
            "03-18 14:22:02.125  2001  2001 E AndroidRuntime: java.lang.OutOfMemoryError: Failed to allocate bytes",
            "E/ActivityManager(  900): ANR in com.other.app (com.other.app/.MainActivity)",
            "03-18 14:23:00.500  1111  1111 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 2001 (RenderThread), pid 2001 (com.target.app)",
            "F/DEBUG   ( 1112): signal 6 (SIGABRT), code -1 (SI_QUEUE), fault addr --------",
            "D StrictMode: StrictMode policy violation; ~duration=120 ms: android.os.StrictMode$StrictModeDiskReadViolation",
            "StrictMode policy violation; ~duration=50 ms",
        ]
    )

    all_res = audit_logcat(mixed_log)
    assert all_res["passed"] is False
    assert all_res["total_lines"] == 9
    assert all_res["fatal_count"] == 1
    assert all_res["anr_count"] == 1
    assert all_res["native_crash_count"] == 2
    assert all_res["oom_count"] == 1
    assert all_res["strict_mode_count"] == 2
    assert len(all_res["incidents"]) == 7

    # Package filter keeps com.target.app incidents and excludes com.other.app ANR
    pkg_res = audit_logcat(mixed_log, package="com.target.app")
    assert pkg_res["passed"] is False
    assert pkg_res["fatal_count"] == 1
    assert pkg_res["oom_count"] == 1
    assert pkg_res["native_crash_count"] == 1
    assert pkg_res["anr_count"] == 0

    clean_res = audit_logcat("03-18 14:25:00.000  1000  1000 I MyApp: Everything healthy\n")
    assert clean_res["passed"] is True
    assert clean_res["incidents"] == []

    # Back-to-back raw FATAL EXCEPTION blocks from different packages must not bleed across blocks
    back_to_back = "\n".join(
        [
            "FATAL EXCEPTION: main",
            "Process: com.app.one, PID: 111",
            "java.lang.RuntimeException: first",
            "FATAL EXCEPTION: worker",
            "Process: com.app.two, PID: 222",
            "java.lang.IllegalStateException: second",
        ]
    )
    two_res = audit_logcat(back_to_back, package="com.app.two")
    assert two_res["fatal_count"] == 1
    assert two_res["incidents"][0]["package"] == "com.app.two"
    one_res = audit_logcat(back_to_back, package="com.app.one")
    assert one_res["fatal_count"] == 1
    assert one_res["incidents"][0]["package"] == "com.app.one"


def test_recorder_compiles_json_pipeline_and_deterministic_python_replay(tmp_path: Path) -> None:
    trace = [
        {"action": "observe", "mode": "compact"},
        {"action": "tap", "locator": 'role:Button[name="Submit"]'},
        {"action": "input", "text": "hello world", "clear": True},
        {"action": "swipe", "direction": "up", "distance": 0.6, "duration_ms": 250},
        {"action": "wait", "text": "Submit", "timeout_s": 1.0},
        {
            "action": "assert",
            "assertions": [
                {"type": "text_exists", "text": "Submit"},
                {"type": "package_equals", "package": "com.example.app"},
            ],
        },
        {"action": "back"},
        {"action": "home"},
    ]

    pipeline = compile_trace_to_pipeline(trace, name="demo_flow")
    assert pipeline["schema"] == "agent-mobile-workflow/1.0"
    assert pipeline["step_count"] == 8
    assert pipeline["assertion_count"] == 1
    assert pipeline["steps"][2] == {"action": "type", "text": "hello world", "clear": True}

    script_a = compile_trace_to_python(trace, name="demo_flow")
    script_b = compile_trace_to_python(trace, name="demo_flow")
    assert script_a == script_b  # deterministic byte-for-byte
    assert "mobile.assert_ui(" in script_a
    assert "mobile.back()" in script_a
    assert "mobile.home()" in script_a

    exported_json = export_workflow(trace, output_format="json", name="demo_flow")
    assert exported_json["format"] == "json"
    assert exported_json["pipeline"] == pipeline

    # Actually execute BOTH compiled JSON pipeline and compiled Python script against FakeAndroidDriver!
    drv = FakeAndroidDriver("SER-REC")
    adapter = AndroidAdapter("SER-REC", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    batch_out = execute_batch(adapter, pipeline["steps"])
    assert batch_out["ok"] is True
    assert batch_out["completed"] == 8

    exec_out = run_code(adapter, script_a)
    assert exec_out["ok"] is True
    assert exec_out["result"]["checkpoint_count"] == 1
    assert exec_out["result"]["checkpoints"][0]["passed"] is True

    # Failing assertion checkpoint in compiled Python raises AssertionFailedError
    bad_trace = [
        {"action": "observe"},
        {"action": "assert", "type": "text_exists", "text": "Nonexistent Element"},
    ]
    bad_script = compile_trace_to_python(bad_trace, name="failing_flow")
    with pytest.raises(AssertionFailedError):
        run_code(adapter, bad_script)


def test_cli_v04_commands_offline_and_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class LogcatDriver(FakeAndroidDriver):
        def shell(self, cmdargs: str | list[str], timeout: float | None = None) -> str:
            _ = (cmdargs, timeout)
            return "03-18 14:22:01.000  100  100 I Demo: clean session\n"

    drv = LogcatDriver("SER-V04")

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

    before_file = tmp_path / "before.xml"
    after_file = tmp_path / "after.xml"
    before_file.write_text(XML_BEFORE, encoding="utf-8")
    after_file.write_text(XML_AFTER, encoding="utf-8")

    # 1. diff-snapshot (offline)
    assert cli.main(["diff-snapshot", "--before", str(before_file), "--after", str(after_file)]) == 0
    diff_env = json.loads(capsys.readouterr().out)
    assert diff_env["ok"] is True
    assert diff_env["data"]["changed"] is True
    assert diff_env["data"]["added_count"] == 1

    # 2. assert-ui (offline pass & fail)
    assertions_file = tmp_path / "assertions.json"
    assertions_file.write_text(
        json.dumps([{"type": "text_exists", "text": "Status: Ready"}]),
        encoding="utf-8",
    )
    assert cli.main(["assert-ui", "--snapshot", str(after_file), "--file", str(assertions_file)]) == 0
    ok_assert = json.loads(capsys.readouterr().out)
    assert ok_assert["data"]["passed"] is True

    assert (
        cli.main(["assert-ui", "--snapshot", str(after_file), "--text-exists", "DoesNotExist"])
        == 1
    )
    fail_assert = json.loads(capsys.readouterr().out)
    assert fail_assert["data"]["passed"] is False

    # Live assert-ui
    assert (
        cli.main(
            [
                "assert-ui",
                "--platform",
                "android",
                "--device",
                "SER-V04",
                "--state",
                str(tmp_path / "st.json"),
                "--lock-dir",
                str(tmp_path),
                "--text-exists",
                "Submit",
                "--package",
                "com.example.app",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["data"]["passed"] is True

    # 3. logcat-audit (offline fail & live pass)
    log_file = tmp_path / "crash.log"
    log_file.write_text(
        "E/AndroidRuntime( 555): FATAL EXCEPTION: main\nProcess: com.demo.app, PID: 555\n",
        encoding="utf-8",
    )
    assert cli.main(["logcat-audit", "--file", str(log_file), "--package", "com.demo.app"]) == 1
    crash_env = json.loads(capsys.readouterr().out)
    assert crash_env["data"]["passed"] is False
    assert crash_env["data"]["fatal_count"] == 1

    assert (
        cli.main(
            [
                "logcat-audit",
                "--platform",
                "android",
                "--device",
                "SER-V04",
                "--state",
                str(tmp_path / "st.json"),
                "--lock-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["data"]["passed"] is True

    # 4. export-workflow (JSON & Python)
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(
        json.dumps(
            [
                {"action": "tap", "locator": "id:submit"},
                {"action": "input", "text": "ok"},
                {"action": "assert", "type": "text_exists", "text": "Submit"},
            ]
        ),
        encoding="utf-8",
    )
    py_out = tmp_path / "replay.py"
    assert (
        cli.main(
            [
                "export-workflow",
                "--file",
                str(trace_file),
                "--format",
                "python",
                "--name",
                "cli_demo",
                "--out",
                str(py_out),
            ]
        )
        == 0
    )
    exp_env = json.loads(capsys.readouterr().out)
    assert exp_env["ok"] is True
    assert exp_env["data"]["assertion_count"] == 1
    assert py_out.is_file()
    assert "WORKFLOW_NAME = 'cli_demo'" in py_out.read_text(encoding="utf-8")


def test_mcp_v04_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class LogcatDriver(FakeAndroidDriver):
        def shell(self, cmdargs: str | list[str], timeout: float | None = None) -> str:
            _ = (cmdargs, timeout)
            return "03-18 14:22:01.000  100  100 E AndroidRuntime: FATAL EXCEPTION: main\n"

    drv = LogcatDriver("SER-MCP4")

    def fake_make_adapter(
        platform: str,
        device_id: str,
        *,
        tracker: Any = None,
        lock_dir: Any = None,
        **_kw: Any,
    ) -> AndroidAdapter:
        return AndroidAdapter(
            device_id,
            backend_factory=lambda _s, _t: drv,
            tracker=tracker,
            lock_dir=lock_dir,
        )

    monkeypatch.setattr("agent_mobile_auto.mcp_server.make_adapter", fake_make_adapter)
    server = MobileMcpServer(lock_dir=tmp_path / "locks", state_dir=tmp_path / "state")
    assert len(TOOLS) >= 20

    # mobile_diff_snapshots (offline)
    r_diff = server.call_tool("mobile_diff_snapshots", {"before": XML_BEFORE, "after": XML_AFTER})
    assert r_diff["isError"] is False
    diff_data = json.loads(r_diff["content"][0]["text"])["data"]
    assert diff_data["changed"] is True
    assert diff_data["added_count"] == 1

    # mobile_assert_ui (live)
    r_assert = server.call_tool(
        "mobile_assert_ui",
        {
            "platform": "android",
            "device": "SER-MCP4",
            "assertions": [
                {"type": "text_exists", "text": "Submit"},
                {"type": "package_equals", "package": "com.example.app"},
            ],
        },
    )
    assert r_assert["isError"] is False
    assert json.loads(r_assert["content"][0]["text"])["data"]["passed"] is True

    # mobile_audit_logcat (offline & live)
    r_log_off = server.call_tool(
        "mobile_audit_logcat",
        {"log_text": "I/App(123): startup complete\n"},
    )
    assert r_log_off["isError"] is False
    assert json.loads(r_log_off["content"][0]["text"])["data"]["passed"] is True

    r_log_live = server.call_tool(
        "mobile_audit_logcat",
        {"platform": "android", "device": "SER-MCP4"},
    )
    assert r_log_live["isError"] is False
    assert json.loads(r_log_live["content"][0]["text"])["data"]["fatal_count"] == 1
