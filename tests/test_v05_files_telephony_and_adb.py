"""Offline unit tests for v0.5.0 features: files, telephony, modern adb, receipts, and hot paths."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_mobile_auto import __version__, cli, learnings, paths
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.backends.android_u2 import AndroidU2Backend
from agent_mobile_auto.daemon import MobileDaemon, call_daemon
from agent_mobile_auto.engine import adb_connect, adb_mdns_services, execute_batch
from agent_mobile_auto.files import adb_files_ls, adb_files_pull, adb_files_push, adb_files_rm
from agent_mobile_auto.lease import set_manual_mode
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.protocol import ActionResult
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.telephony import (
    dial_number,
    get_call_state,
    hangup_call,
    parse_telephony_registry,
    send_dtmf,
)
from tests.test_adapters_and_batch import SAMPLE_ANDROID_XML, FakeAndroidDriver

SERIAL = "TEST_ANDROID_SERIAL_01"

SAMPLE_REGISTRY = """
last known state:
  Phone Id=0
    mCallState=0
    mServiceState={mVoiceRegState=0(IN_SERVICE), mOperatorAlphaLong=CarrierA}
  Phone Id=1
    mCallState=2
    mServiceState={mVoiceRegState=0(IN_SERVICE), mOperatorAlphaLong=CarrierB}
"""


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["adb"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_version_is_050() -> None:
    assert __version__ == "0.5.0"


# --- 1. Modern adb resolution & mDNS retry ---


def test_resolve_adb_exe_prefers_modern_over_legacy_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exe_name = "adb.exe" if os.name == "nt" else "adb"
    old_dir = tmp_path / "old_adb"
    new_dir = tmp_path / "new_adb"
    override_dir = tmp_path / "override_adb"
    for d in (old_dir, new_dir, override_dir):
        d.mkdir(parents=True, exist_ok=True)
    old_exe = old_dir / exe_name
    new_exe = new_dir / exe_name
    override_exe = override_dir / exe_name
    for f in (old_exe, new_exe, override_exe):
        f.write_text("stub", encoding="utf-8")

    monkeypatch.delenv("AGENT_MOBILE_ADB_EXE", raising=False)
    monkeypatch.delenv("ADBUTILS_ADB_PATH", raising=False)
    monkeypatch.setenv("PATH", f"{old_dir}{os.pathsep}{new_dir}")
    monkeypatch.setattr(paths.shutil, "which", lambda _name: str(old_exe))

    def _fake_probe(exe: str, timeout: float = 3.0) -> tuple[tuple[int, int, int], tuple[int, ...]]:
        norm = os.path.normcase(os.path.abspath(exe))
        if norm == os.path.normcase(os.path.abspath(str(old_exe))):
            return (1, 0, 32), (0,)
        if norm == os.path.normcase(os.path.abspath(str(new_exe))):
            return (1, 0, 41), (37, 0, 0)
        return (1, 0, 41), (36, 0, 0)

    monkeypatch.setattr(paths, "_probe_adb_version", _fake_probe)
    paths.clear_adb_exe_cache()

    resolved = paths.resolve_adb_exe()
    assert os.path.normcase(os.path.abspath(resolved)) == os.path.normcase(os.path.abspath(str(new_exe)))

    pinned = paths.ensure_adbutils_adb_path()
    assert pinned == resolved
    assert os.environ.get("ADBUTILS_ADB_PATH") == resolved

    monkeypatch.setenv("ADBUTILS_ADB_PATH", "custom-adbutils-adb")
    paths.ensure_adbutils_adb_path()
    assert os.environ.get("ADBUTILS_ADB_PATH") == "custom-adbutils-adb"

    monkeypatch.setenv("AGENT_MOBILE_ADB_EXE", str(override_exe))
    assert paths.resolve_adb_exe() == str(override_exe)
    paths.clear_adb_exe_cache()


def test_adb_connect_rejects_failed_message_even_with_rc_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mobile_auto.engine.resolve_adb_exe", lambda: "adb-mock")
    monkeypatch.setattr(
        "agent_mobile_auto.engine.subprocess.run",
        lambda *a, **kw: _cp(0, "failed to connect to 192.0.2.10:5555"),
    )
    assert adb_connect("192.0.2.10:5555")["ok"] is False

    monkeypatch.setattr(
        "agent_mobile_auto.engine.subprocess.run",
        lambda *a, **kw: _cp(0, "connected to 192.0.2.10:5555"),
    )
    assert adb_connect("192.0.2.10:5555")["ok"] is True


def test_adb_mdns_services_retry_and_cli_wifi_mdns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("agent_mobile_auto.engine.resolve_adb_exe", lambda: "adb-mock")
    calls: list[list[str]] = []
    sleeps: list[float] = []

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if len(calls) == 1:
            return _cp(
                0,
                "* daemon not running; starting now at tcp:5037\n"
                "* daemon started successfully\n"
                "List of discovered mdns services\n",
            )
        return _cp(
            0,
            "List of discovered mdns services\n"
            "adb-TEST_ANDROID_SERIAL_01-abc\t_adb-tls-connect._tcp\t192.0.2.58:41201\n",
        )

    monkeypatch.setattr("agent_mobile_auto.engine.subprocess.run", _fake_run)
    monkeypatch.setattr("agent_mobile_auto.engine.time.sleep", lambda s: sleeps.append(s))

    services = adb_mdns_services(wait_seconds=1.0)
    assert len(calls) == 2
    assert sleeps == [1.0]
    assert services == [
        {
            "name": "adb-TEST_ANDROID_SERIAL_01-abc",
            "service": "_adb-tls-connect._tcp",
            "endpoint": "192.0.2.58:41201",
        }
    ]

    monkeypatch.setattr(cli, "adb_mdns_services", lambda wait_seconds=2.0: services)
    assert cli.main(["wifi", "mdns", "--wait", "0"]) == 0
    mdns_env = json.loads(capsys.readouterr().out)
    assert mdns_env["ok"] is True
    assert mdns_env["data"]["count"] == 1
    assert mdns_env["data"]["services"][0]["endpoint"] == "192.0.2.58:41201"

    def _boom(wait_seconds: float = 2.0) -> list[dict[str, str]]:
        raise RuntimeError("mdns failed")

    monkeypatch.setattr(cli, "adb_mdns_services", _boom)
    assert cli.main(["wifi", "mdns", "--wait", "0"]) == 1
    err_env = json.loads(capsys.readouterr().out)
    assert err_env["ok"] is False
    assert "mdns failed" in err_env["error"]["message"]


# --- 2. Explicitly targeted ADB file primitives ---


def test_files_push_with_media_scan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local_file = tmp_path / "sample.jpg"
    local_file.write_bytes(b"jpg-bytes-123")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "am broadcast" in cmd[-1]:
            return _cp(0, "Broadcast completed: result=0")
        return _cp(0, "1 file pushed")

    monkeypatch.setattr("agent_mobile_auto.files.resolve_adb_exe", lambda: "adb")
    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", fake_run)

    res = adb_files_push(SERIAL, local_file, "/sdcard/Pictures/Review/261211-0900-sample.jpg", media_scan=True)
    assert res["ok"] is True
    assert res["serial"] == SERIAL
    assert res["size_bytes"] == len(b"jpg-bytes-123")
    assert len(res["sha256"]) == 64
    assert res["media_scan_ok"] is True
    assert len(calls) == 3
    assert calls[0][:4] == ["adb", "-s", SERIAL, "shell"]
    assert "mkdir -p /sdcard/Pictures/Review" in calls[0][4]
    assert calls[1] == ["adb", "-s", SERIAL, "push", str(local_file), "/sdcard/Pictures/Review/261211-0900-sample.jpg"]
    assert "MEDIA_SCANNER_SCAN_FILE" in calls[2][4]


def test_files_push_missing_local_file(tmp_path: Path) -> None:
    res = adb_files_push(SERIAL, tmp_path / "missing.mp3", "/sdcard/Podcasts/Review/a.mp3")
    assert res["ok"] is False
    assert "does not exist" in res["error"]


def test_files_pull(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dest = tmp_path / "nested" / "pulled.mp3"

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[:4] == ["adb", "-s", SERIAL, "pull"]
        Path(cmd[5]).write_bytes(b"audio-content")
        return _cp(0, "1 file pulled")

    monkeypatch.setattr("agent_mobile_auto.files.resolve_adb_exe", lambda: "adb")
    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", fake_run)

    res = adb_files_pull(SERIAL, "/sdcard/Podcasts/Review/a.mp3", dest)
    assert res["ok"] is True
    assert res["size_bytes"] == len(b"audio-content")
    assert len(res["sha256"]) == 64


def test_files_ls_existing_and_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ls_output = "\n".join(
        [
            "total 16",
            "drwxrwx--- 2 u0_a123 media_rw 4096 2026-12-11 08:00 .",
            "drwxrwx--- 5 u0_a123 media_rw 4096 2026-12-11 08:00 ..",
            "-rw-rw---- 1 u0_a123 media_rw 2048 2026-12-11 08:01 sample.mp3",
            "drwxrwx--- 2 u0_a123 media_rw 4096 2026-12-11 08:02 sub",
        ]
    )
    monkeypatch.setattr("agent_mobile_auto.files.resolve_adb_exe", lambda: "adb")
    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", lambda *a, **kw: _cp(0, ls_output))

    res = adb_files_ls(SERIAL, "/sdcard/Podcasts/Review")
    assert res["ok"] is True
    assert res["exists"] is True
    assert res["count"] == 2
    assert res["items"][0]["name"] == "sample.mp3"
    assert res["items"][0]["is_dir"] is False
    assert res["items"][0]["size_bytes"] == 2048
    assert res["items"][1]["is_dir"] is True

    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", lambda *a, **kw: _cp(0, "__AMA_MISSING__"))
    res_missing = adb_files_ls(SERIAL, "/sdcard/Podcasts/NotHere")
    assert res_missing == {
        "ok": True,
        "exists": False,
        "serial": SERIAL,
        "remote_dir": "/sdcard/Podcasts/NotHere",
        "count": 0,
        "items": [],
    }


def test_files_rm_safety_and_states(monkeypatch: pytest.MonkeyPatch) -> None:
    res_no_yes = adb_files_rm(SERIAL, "/sdcard/Podcasts/Review/a.mp3", yes=False)
    assert res_no_yes["ok"] is False
    assert res_no_yes["status"] == "refused"

    for bad_path in [
        "/",
        "/sdcard",
        "/sdcard/",
        "/storage/emulated/0",
        "/sdcard/../a",
        "/sdcard/Podcasts/*.mp3",
        "/sdcard/dir/",
    ]:
        with pytest.raises(ValueError):
            adb_files_rm(SERIAL, bad_path, yes=True)

    monkeypatch.setattr("agent_mobile_auto.files.resolve_adb_exe", lambda: "adb")
    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", lambda *a, **kw: _cp(0, "__AMA_IS_DIR__"))
    res_dir = adb_files_rm(SERIAL, "/sdcard/Podcasts/Review", yes=True)
    assert res_dir["ok"] is False
    assert res_dir["status"] == "refused_dir"

    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", lambda *a, **kw: _cp(0, "__AMA_MISSING__"))
    res_missing = adb_files_rm(SERIAL, "/sdcard/Podcasts/Review/gone.mp3", yes=True)
    assert res_missing["ok"] is True
    assert res_missing["status"] == "missing"

    monkeypatch.setattr("agent_mobile_auto.files.subprocess.run", lambda *a, **kw: _cp(0, "__AMA_DELETED__"))
    res_del = adb_files_rm(SERIAL, "/sdcard/Podcasts/Review/a.mp3", yes=True)
    assert res_del["ok"] is True
    assert res_del["status"] == "deleted"


def test_cli_files_requires_device_and_respects_manual_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["files", "ls", "/sdcard/Podcasts/Review"])
    assert exc.value.code == 2

    monkeypatch.setattr(
        cli,
        "adb_files_ls",
        lambda serial, remote_dir: {
            "ok": True,
            "exists": True,
            "serial": serial,
            "remote_dir": remote_dir,
            "count": 0,
            "items": [],
        },
    )
    assert cli.main(["files", "ls", "--device", SERIAL, "/sdcard/Podcasts/Review"]) == 0
    env = json.loads(capsys.readouterr().out)
    assert env["ok"] is True
    assert env["data"]["serial"] == SERIAL

    set_manual_mode("android", SERIAL, owner="human", task="manual", lock_dir=tmp_path)
    assert (
        cli.main(
            ["files", "rm", "--device", SERIAL, "--lock-dir", str(tmp_path), "--yes", "/sdcard/tmp/a.txt"]
        )
        == 2
    )
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "MANUAL_TAKEOVER"


# --- 3. Telephony (call dial / hangup / state / dtmf) ---


def test_parse_telephony_registry() -> None:
    parsed = parse_telephony_registry(SAMPLE_REGISTRY)
    assert parsed["call_state"] == 2
    assert parsed["call_state_name"] == "OFFHOOK"
    assert parsed["operator"] == "CarrierA, CarrierB"
    assert len(parsed["slots"]) == 2
    assert parsed["slots"][0]["call_state_name"] == "IDLE"
    assert parsed["slots"][1]["call_state_name"] == "OFFHOOK"


def test_telephony_actions_and_manual_lock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_runner(serial: str, *args: str) -> subprocess.CompletedProcess[str]:
        calls.append((serial, args))
        return _cp(0, "Starting: Intent")

    assert dial_number(SERIAL, "+15550000000", lock_dir=tmp_path, runner=fake_runner)["ok"] is True
    assert send_dtmf(SERIAL, "2", lock_dir=tmp_path, runner=fake_runner)["keycode"] == "KEYCODE_2"
    assert hangup_call(SERIAL, lock_dir=tmp_path, runner=fake_runner)["ok"] is True
    assert len(calls) == 3

    st = get_call_state(SERIAL, runner=lambda s, *a: _cp(0, SAMPLE_REGISTRY))
    assert st["ok"] is True and st["call_state"] == 2

    with pytest.raises(ValueError):
        dial_number(SERIAL, "abc-not-a-number", lock_dir=tmp_path)
    with pytest.raises(ValueError):
        send_dtmf(SERIAL, "Z", lock_dir=tmp_path)

    set_manual_mode("android", SERIAL, owner="human", task="manual", lock_dir=tmp_path)
    blocked = dial_number(SERIAL, "+15550000000", lock_dir=tmp_path)
    assert blocked["ok"] is False and blocked["state"] == "BLOCKED"
    assert blocked["code"] == "MANUAL_TAKEOVER"

    # CLI accepts both --device and --serial and exits 2 on MANUAL_TAKEOVER
    rc = cli.main(["call", "dial", "--device", SERIAL, "--number", "+15550000000", "--lock-dir", str(tmp_path)])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "MANUAL_TAKEOVER"


# --- 4. Batch receipt & daemon response-loss safety ---


def test_batch_receipt_and_stops_on_needs_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drv = FakeAndroidDriver("SER-RCPT")
    adapter = AndroidAdapter("SER-RCPT", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    def _unexpected_render(*args: Any, **kwargs: Any) -> str:
        pytest.fail("Batch receipt rendered an intermediate compact snapshot")

    monkeypatch.setattr("agent_mobile_auto.snapshot.render_compact", _unexpected_render)
    steps = [
        {"action": "observe", "interactive_only": True},
        {"action": "wait", "text": "Submit"},
        {"action": "tap", "locator": 'role:Button[name="Submit"]', "refresh": False},
    ]
    receipt = execute_batch(adapter, steps, receipt=True)
    assert receipt["ok"] is True
    assert receipt["state"] == "SUCCESS"
    assert receipt["completed"] == 3
    assert "steps" not in receipt

    monkeypatch.setattr(
        adapter,
        "tap",
        lambda *a, **kw: ActionResult(False, "NEEDS_REVIEW", "tap", 1.0),
    )
    pending = execute_batch(
        adapter,
        [*steps, {"action": "type", "text": "never sent"}],
        stop_on_error=False,
        receipt=True,
    )
    assert pending["state"] == "NEEDS_REVIEW"
    assert pending["first_failure"] == {"index": 2, "action": "tap"}
    assert pending["completed"] == 3
    assert not any(ev[0] == "type" for ev in drv.events)


def test_daemon_batch_receipt_and_mutating_response_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    created: list[FakeAndroidDriver] = []

    def factory(
        platform: str,
        device_id: str,
        *,
        tracker: Any = None,
        lock_dir: Any = None,
        verify_before_tap: bool = True,
        **_kw: Any,
    ) -> AndroidAdapter:
        drv = FakeAndroidDriver(device_id)
        created.append(drv)
        return AndroidAdapter(
            device_id,
            backend_factory=lambda _s, _t: drv,
            tracker=tracker,
            lock_dir=lock_dir,
            verify_before_tap=verify_before_tap,
        )

    daemon = MobileDaemon(
        port=0,
        idle_timeout_s=0,
        data_dir=tmp_path / "data",
        lock_dir=tmp_path / "locks",
        state_dir=tmp_path / "state",
        adapter_factory=factory,
    )
    info = daemon.start_background()
    try:
        assert info["batch_receipt"] is True
        rcpt = call_daemon(
            "batch",
            {"platform": "android", "device": "SER-DR", "steps": [{"action": "observe"}], "receipt": True},
            data_dir=tmp_path / "data",
        )
        assert rcpt is not None and rcpt[1] == 0
        assert rcpt[0]["data"]["completed"] == 1
        assert "steps" not in rcpt[0]["data"]
    finally:
        daemon.stop()

    # Mutating batch response loss must return NEEDS_REVIEW instead of retrying locally
    fake_info = {"host": "127.0.0.1", "port": 12345, "token": "tok", "batch_receipt": True}
    monkeypatch.setattr(cli, "read_daemon_info", lambda: fake_info)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(http.client.RemoteDisconnected("dropped")),
    )
    monkeypatch.setattr(
        cli,
        "make_adapter",
        lambda *a, **kw: pytest.fail("CLI retried mutating batch after daemon response loss"),
    )
    batch_file = tmp_path / "steps.json"
    batch_file.write_text(json.dumps([{"action": "home"}]), encoding="utf-8")
    rc = cli.main(
        ["batch", "--platform", "android", "--device", SERIAL, "--file", str(batch_file), "--receipt"]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"]["code"] == "NEEDS_REVIEW"
    assert out["error"]["details"]["state"] == "NEEDS_REVIEW"


# --- 5. Hot-path optimizations, prefer_native_set_text, swipe_xy, toast, MCP ---


def test_hot_paths_screen_cache_no_double_dump_and_mobile_session_helpers(tmp_path: Path) -> None:
    class CountingDriver(FakeAndroidDriver):
        def __init__(self, serial: str, timeout: float = 20.0) -> None:
            super().__init__(serial, timeout)
            self.dump_calls = 0
            self.info_calls = 0
            self.toast_msg = "saved"

        def info(self) -> dict[str, Any]:
            self.info_calls += 1
            return super().info()

        def dump_hierarchy(self, compressed: bool = True, wait_idle_timeout: float | None = None) -> str:
            self.dump_calls += 1
            return SAMPLE_ANDROID_XML

        def reset_toast(self) -> None:
            self.toast_msg = ""

        def get_toast(self, timeout: float = 0.2, reset: bool = False) -> str:
            return self.toast_msg

    drv = CountingDriver("SER-HOT")
    adapter = AndroidAdapter("SER-HOT", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    adapter.observe(mode="compact")
    adapter.observe(mode="compact")
    adapter.observe(mode="compact")
    assert drv.info_calls == 1
    assert drv.dump_calls == 3

    before = drv.dump_calls
    res = adapter.tap_locator('role:Button[name="Submit"]', refresh=True)
    assert res.ok is True
    assert drv.dump_calls - before == 1

    b = execute_batch(
        adapter,
        [{"action": "swipe_xy", "x1": 100, "y1": 500, "x2": 100, "y2": 200, "duration_ms": 180}],
    )
    assert b["ok"] is True
    assert ("swipe", 100, 500, 100, 200) in drv.events

    ex = run_code(
        adapter,
        """
mobile.observe(mode="compact")
assert len(mobile.elements) > 0
mobile.swipe_xy(200, 1000, 200, 400, duration_ms=180)
mobile.tap_xy(100, 200, verify=False)
xml = mobile.dump_xml()
t = mobile.toast()
mobile.reset_toast()
result = {"xml_ok": "<hierarchy" in xml, "toast": t, "after_reset": mobile.toast()}
""",
    )
    assert ex["ok"] is True
    assert ex["result"] == {"xml_ok": True, "toast": "saved", "after_reset": ""}


def test_prefer_native_set_text_skips_ime_queries(tmp_path: Path) -> None:
    class _Focused:
        def __init__(self) -> None:
            self.exists = True
            self.last_text = ""

        def clear_text(self) -> None:
            self.last_text = ""

        def set_text(self, value: str) -> None:
            self.last_text = value

    class _FakeU2Device:
        def __init__(self) -> None:
            self.focused = _Focused()
            self.shell_calls: list[Any] = []
            self.ime_queries = 0

        def __call__(self, focused: bool = False) -> _Focused:
            assert focused is True
            return self.focused

        def is_input_ime_installed(self) -> bool:
            self.ime_queries += 1
            return False

        def shell(self, cmdargs: Any, timeout: float = 60.0) -> Any:
            self.shell_calls.append(cmdargs)
            return type("Resp", (), {"output": ""})()

    backend = object.__new__(AndroidU2Backend)
    fake_u2 = _FakeU2Device()
    backend.serial = SERIAL
    backend.command_timeout = 10.0
    backend.device = fake_u2
    backend._cached_ime_installed = None
    backend._prefer_adb_input = False
    backend._prefer_adb_screenshot = False
    backend._cached_screen_size = None
    backend._scrcpy = None
    backend._scrcpy_failed = True
    backend._prefer_scrcpy_input = False

    backend.type_text("fast native input", clear=True, prefer_native_set_text=True)
    assert fake_u2.focused.last_text == "fast native input"
    assert fake_u2.shell_calls == []
    assert fake_u2.ime_queries == 0

    prof = learnings.AppLearning(app_id="com.example.form", prefer_native_set_text=True)
    learnings.save_app_learning(prof, learnings_dir=tmp_path)
    loaded = learnings.load_app_learning("com.example.form", learnings_dir=tmp_path)
    assert loaded is not None and loaded.prefer_native_set_text is True


def test_cli_no_pre_tap_verify_forwards_to_daemon(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(cli, "read_daemon_info", lambda: {"host": "127.0.0.1", "port": 12345, "token": "t"})

    def fake_call_daemon(cmd: str, params: dict[str, Any] | None = None, **kwargs: Any) -> tuple[dict[str, Any], int]:
        captured.append((cmd, params or {}))
        return {"ok": True, "command": cmd, "data": {"state": "SUCCESS", "via_daemon": True}}, 0

    monkeypatch.setattr(cli, "call_daemon", fake_call_daemon)
    rc = cli.main(
        [
            "tap",
            'role:Button[name="Submit"]',
            "--platform",
            "android",
            "--device",
            SERIAL,
            "--no-pre-tap-verify",
        ]
    )
    assert rc == 0
    assert len(captured) == 1
    assert captured[0][0] == "tap"
    assert captured[0][1]["verify_before_tap"] is False
    assert json.loads(capsys.readouterr().out)["data"]["via_daemon"] is True


def test_mcp_v05_batch_receipt_swipe_xy_files_and_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv = FakeAndroidDriver("SER-MCP5")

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

    monkeypatch.setattr("agent_mobile_auto.mcp_server.make_adapter", fake_make_adapter)
    monkeypatch.setattr(
        "agent_mobile_auto.mcp_server.adb_files_ls",
        lambda dev, rdir: {"ok": True, "exists": True, "serial": dev, "remote_dir": rdir, "count": 0, "items": []},
    )
    monkeypatch.setattr(
        "agent_mobile_auto.mcp_server.get_call_state",
        lambda dev: {"ok": True, "serial": dev, "call_state": 0, "call_state_name": "IDLE"},
    )

    server = MobileMcpServer(lock_dir=tmp_path / "locks", state_dir=tmp_path / "state")

    r_batch = server.call_tool(
        "mobile_batch",
        {"platform": "android", "device": "SER-MCP5", "steps": [{"action": "observe"}], "receipt": True},
    )
    assert r_batch["isError"] is False
    b_data = json.loads(r_batch["content"][0]["text"])["data"]
    assert b_data["state"] == "SUCCESS" and "steps" not in b_data

    r_swipe = server.call_tool(
        "mobile_swipe",
        {"platform": "android", "device": "SER-MCP5", "x1": 10, "y1": 200, "x2": 10, "y2": 50},
    )
    assert r_swipe["isError"] is False
    assert ("swipe", 10, 200, 10, 50) in drv.events

    r_tap = server.call_tool(
        "mobile_tap",
        {"platform": "android", "device": "SER-MCP5", "locator": 'role:Button[name="Submit"]', "verify_before_tap": False},
    )
    assert r_tap["isError"] is False

    r_files = server.call_tool("mobile_files", {"action": "ls", "device": SERIAL, "remote_dir": "/sdcard/Download"})
    assert r_files["isError"] is False
    assert json.loads(r_files["content"][0]["text"])["data"]["remote_dir"] == "/sdcard/Download"

    r_call = server.call_tool("mobile_call", {"action": "state", "device": SERIAL})
    assert r_call["isError"] is False
    assert json.loads(r_call["content"][0]["text"])["data"]["call_state_name"] == "IDLE"
