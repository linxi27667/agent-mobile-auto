"""Comprehensive offline unit tests for v0.6.0 mobile automation hardening capabilities."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_mobile_auto import cli
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.backends import android_u2, scrcpy_control
from agent_mobile_auto.backends.scrcpy_control import (
    DEVICE_MSG_ACK_CLIPBOARD,
    DEVICE_MSG_CLIPBOARD,
    TYPE_GET_CLIPBOARD,
    TYPE_SET_CLIPBOARD,
    ScrcpyControlChannel,
    detect_scrcpy_version,
    encode_set_clipboard_event,
)
from agent_mobile_auto.engine import execute_batch
from agent_mobile_auto.errors import (
    ErrorCode,
    InvalidArgsError,
    LeaseError,
    ManualTakeoverError,
    PreemptionError,
    SearchVerificationError,
)
from agent_mobile_auto.guards import (
    InteractionGuard,
    PhaseJournal,
    ScreenLine,
    TargetSpec,
    abandon_share_sheet,
    cut_or_unreadable_match,
    detect_numeric_keypad,
    guarded_unlock_yield,
    has_modal_risk_signal,
    search_result_hits,
    select_collision_free_short_query,
    title_matches_target,
    truncated_group_hits,
    verify_search_box_echo,
    verify_search_focus_transition,
    verify_share_dialog,
    verify_share_sheet_exit,
    verify_short_query_echo,
    wait_past_notification_banner,
    wait_top_header_visible,
    wait_until_device_idle,
)
from agent_mobile_auto.lease import (
    DeviceLease,
    canonical_device_id,
    clear_identity_cache,
    is_network_device_id,
)
from agent_mobile_auto.mcp_server import MobileMcpServer
from tests.test_adapters_and_batch import SAMPLE_ANDROID_XML, FakeAndroidDriver

# ---------------------------------------------------------------------------
# 1. Call-time accessibility degradation & scrcpy clipboard paste/read
# ---------------------------------------------------------------------------


def test_audio_mode_parsing_and_scrcpy_clipboard_packets_and_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dumpsys_normal = (
        "  mAudioModeOwner: AudioModeInfo: mMode=MODE_NORMAL, mPid=0, mUid=0\n"
        "  mScoAudioMode: SCO_MODE_VIRTUAL_CALL\n"
        "12-25 08:39:15:941 setMode(MODE_IN_CALL) from package=com.android.server.telecom pid=3705\n"
        "12-24 15:07:24:863 setMode(MODE_IN_COMMUNICATION) from package=com.example.voip pid=27035\n"
    )
    assert android_u2.parse_audio_mode(dumpsys_normal) == "MODE_NORMAL"
    assert (
        android_u2.parse_audio_mode(
            "  mAudioModeOwner: AudioModeInfo: mMode=MODE_IN_COMMUNICATION, mPid=123, mUid=100\n"
        )
        == "MODE_IN_COMMUNICATION"
    )
    assert android_u2.parse_audio_mode("  Mode: MODE_IN_CALL\n") == "MODE_IN_CALL"
    assert android_u2.parse_audio_mode("") == ""

    # TYPE_SET_CLIPBOARD binary framing
    text = "Hello 世界\nLine2✨"
    pkt = encode_set_clipboard_event(text, paste=True, sequence=42)
    msg_type, seq, paste_flag, payload_len = struct.unpack(">BQBI", pkt[:14])
    assert (msg_type, seq, paste_flag) == (TYPE_SET_CLIPBOARD, 42, 1)
    assert payload_len == len(text.encode("utf-8"))
    assert pkt[14:].decode("utf-8") == text

    # Version detection from directory name and explicit override
    ver_dir = tmp_path / "scrcpy-win64-v3.3.1"
    ver_dir.mkdir()
    jar = ver_dir / "scrcpy-server"
    jar.write_bytes(b"jar")
    monkeypatch.delenv("AGENT_MOBILE_SCRCPY_VERSION", raising=False)
    monkeypatch.setattr(scrcpy_control.shutil, "which", lambda _n: None)
    assert detect_scrcpy_version(jar) == "3.3.1"
    assert detect_scrcpy_version(jar, explicit="3.2") == "3.2"

    # get_clipboard skips DEVICE_MSG_ACK_CLIPBOARD frames and returns UTF-8 text
    payload = "剪贴板原文".encode()
    wire = (
        struct.pack(">BQ", DEVICE_MSG_ACK_CLIPBOARD, 99)
        + struct.pack(">BI", DEVICE_MSG_CLIPBOARD, len(payload))
        + payload
    )

    class _FakeSock:
        def __init__(self, stream: bytes) -> None:
            self.stream = bytearray(stream)
            self.sent: list[bytes] = []
            self.timeouts: list[float] = []

        def sendall(self, data: bytes) -> None:
            self.sent.append(data)

        def settimeout(self, t: float) -> None:
            self.timeouts.append(t)

        def recv(self, n: int) -> bytes:
            chunk = bytes(self.stream[:n])
            del self.stream[:n]
            return chunk

    chan = ScrcpyControlChannel("SER-CLIP", server_jar=jar)
    fake_sock = _FakeSock(wire)
    chan._sock = fake_sock  # type: ignore[assignment]
    assert chan.get_clipboard(timeout=0.5) == "剪贴板原文"
    assert fake_sock.sent[0] == struct.pack(">BB", TYPE_GET_CLIPBOARD, 0)


def test_call_safe_scrcpy_paste_fallback_and_adapter_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeScrcpy:
        is_available = True

        def __init__(self, should_fail: bool = False) -> None:
            self.should_fail = should_fail
            self.pastes: list[tuple[str, bool]] = []
            self.closed = False

        def set_clipboard(self, text: str, *, paste: bool = True, sequence: int = 0) -> None:
            if self.should_fail:
                raise RuntimeError("socket closed")
            self.pastes.append((text, paste))

        def close(self) -> None:
            self.closed = True

    class _FakeDevice:
        def __init__(self) -> None:
            self.settings: dict[str, object] = {}
            self.clip_calls: list[tuple[str, str]] = []
            self.shell_calls: list[str] = []

        def set_clipboard(self, text: str, label: str = "") -> None:
            self.clip_calls.append((text, label))

        def shell(self, cmdargs: Any, timeout: float = 60.0) -> Any:
            cmd = " ".join(cmdargs) if isinstance(cmdargs, list) else str(cmdargs)
            self.shell_calls.append(cmd)
            return SimpleNamespace(output="", returncode=0)

    backend = object.__new__(android_u2.AndroidU2Backend)
    fake_dev = _FakeDevice()
    backend.serial = "SER-CALL-01"
    backend.command_timeout = 10.0
    backend.device = fake_dev
    backend._configured_wait_idle_ms = None
    backend._cached_ime_installed = None
    backend._prefer_adb_input = False
    backend._prefer_adb_screenshot = False
    backend._a11y_degraded = False
    backend._a11y_degraded_reason = ""
    backend.last_type_method = ""
    backend._cached_screen_size = None
    backend._scrcpy_failed = False
    backend._prefer_scrcpy_input = False

    good_scrcpy = _FakeScrcpy()
    backend._scrcpy = good_scrcpy  # type: ignore[assignment]
    backend.enter_call_safe_mode("active_call:MODE_IN_COMMUNICATION")

    backend.type_text("你好\n测试", clear=False, prefer_clipboard=True, prefer_native_set_text=True)
    assert good_scrcpy.pastes == [("你好\n测试", True)]
    assert backend.last_type_method == "scrcpy_clipboard"
    assert fake_dev.clip_calls == []

    bad_scrcpy = _FakeScrcpy(should_fail=True)
    backend._scrcpy = bad_scrcpy  # type: ignore[assignment]
    backend.type_text("fallback", clear=False, prefer_clipboard=True, prefer_native_set_text=True)
    assert bad_scrcpy.closed is True
    assert backend._scrcpy_failed is True
    assert fake_dev.clip_calls == [("fallback", "agent-mobile-auto")]
    assert "input keyevent 279" in fake_dev.shell_calls
    assert backend.last_type_method == "u2_clipboard"

    # Now test AndroidAdapter end-to-end call degradation -> auto recovery -> timeout degradation -> MCP
    class _CallDriver(FakeAndroidDriver):
        def __init__(self, serial: str, timeout: float = 20.0) -> None:
            super().__init__(serial, timeout)
            self.fg = "com.tencent.mm"
            self.call_active = True
            self.audio_mode = "MODE_IN_COMMUNICATION"
            self._a11y_degraded = False
            self._a11y_degraded_reason = ""
            self.last_type_method = ""
            self.dump_calls = 0
            self.info_calls = 0
            self.wm_calls = 0
            self.raise_on_dump: Exception | None = None
            self.last_type_kwargs: dict[str, Any] = {}

        def is_call_active(self) -> tuple[bool, str]:
            return (self.call_active, self.audio_mode)

        def enter_call_safe_mode(self, reason: str) -> None:
            self._a11y_degraded = True
            self._a11y_degraded_reason = reason

        def clear_call_safe_mode_if_recovered(self) -> None:
            if self._a11y_degraded_reason.startswith("active_call:"):
                self._a11y_degraded = False
                self._a11y_degraded_reason = ""

        def adb_screen_size(self) -> tuple[int, int]:
            self.wm_calls += 1
            return (1440, 3168)

        def info(self) -> dict[str, Any]:
            self.info_calls += 1
            return super().info()

        def dump_hierarchy(
            self,
            compressed: bool = True,
            wait_idle_timeout: float | None = None,
            http_timeout: float | None = None,
        ) -> str:
            self.dump_calls += 1
            if self.raise_on_dump is not None:
                raise self.raise_on_dump
            return SAMPLE_ANDROID_XML

        def type_text(
            self,
            text: str,
            clear: bool = False,
            prefer_clipboard: bool = False,
            prefer_native_set_text: bool = False,
        ) -> None:
            self.last_type_kwargs = {
                "clear": clear,
                "prefer_clipboard": prefer_clipboard,
                "prefer_native_set_text": prefer_native_set_text,
            }
            self.last_type_method = "scrcpy_clipboard"
            self.events.append(("type", text, clear))

    drv = _CallDriver("SER-CALL-02")
    adapter = AndroidAdapter("SER-CALL-02", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    # 1. Active call + accessibility-shielded app -> degrades immediately without calling dump_hierarchy
    snap, rendered = adapter.observe()
    assert drv.dump_calls == 0
    assert drv.info_calls == 0
    assert drv.wm_calls == 1
    assert snap.screen_size == (1440, 3168)
    assert adapter.last_observe_degraded is True
    assert "[DEGRADED:active_call:MODE_IN_COMMUNICATION]" in rendered

    t_res = adapter.type_text("hello")
    assert t_res.ok is True
    assert t_res.detail["method"] == "scrcpy_clipboard"
    assert drv.last_type_kwargs["prefer_clipboard"] is True
    assert drv.last_type_kwargs["prefer_native_set_text"] is True

    # 2. Call ends -> recovers normal hierarchy observation
    drv.call_active = False
    drv.audio_mode = "MODE_NORMAL"
    drv.fg = "com.example.demo"
    snap2, rendered2 = adapter.observe()
    assert drv.dump_calls == 1
    assert adapter.last_observe_degraded is False
    assert "[DEGRADED:" not in rendered2
    assert len(snap2.elements) > 0

    # 3. UiAutomator timeout degrades cleanly instead of crashing
    drv.raise_on_dump = TimeoutError("dumpWindowHierarchy timed out")
    snap3, rendered3 = adapter.observe()
    assert adapter.last_observe_degraded is True
    assert adapter.last_observe_degraded_reason == "uiautomator_timeout"
    assert "[DEGRADED:uiautomator_timeout]" in rendered3
    assert snap3.elements == []

    # 4. MCP mobile_observe surfaces degraded fields only when degraded
    monkeypatch.setattr("agent_mobile_auto.mcp_server.make_adapter", lambda *a, **kw: adapter)
    server = MobileMcpServer(lock_dir=tmp_path / "l", state_dir=tmp_path / "s")
    resp = server.call_tool("mobile_observe", {"platform": "android", "device": "SER-CALL-02"})
    data = json.loads(resp["content"][0]["text"])["data"]
    assert data["degraded"] is True
    assert data["degraded_reason"] == "uiautomator_timeout"

    drv.raise_on_dump = None
    drv._a11y_degraded = False
    drv._a11y_degraded_reason = ""
    resp_ok = server.call_tool("mobile_observe", {"platform": "android", "device": "SER-CALL-02"})
    data_ok = json.loads(resp_ok["content"][0]["text"])["data"]
    assert "degraded" not in data_ok


# ---------------------------------------------------------------------------
# 2. Human-in-the-loop preemption & last-millisecond touch/unlock yield guard
# ---------------------------------------------------------------------------


class _FakeProbe:
    def __init__(self) -> None:
        self.touches = 0
        self.calling = False
        self.is_awake = True
        self.idle_s = 10.0
        self.is_locked = True
        self.current_focus = ("com.example.chat", ".ChatActivity")
        self.taps: list[tuple[float, float]] = []
        self.waits: list[float] = []
        self.clock_val = 0.0

    def touch_count(self) -> int:
        return self.touches

    def in_call(self) -> bool:
        return self.calling

    def awake(self) -> bool:
        return self.is_awake

    def idle_seconds(self) -> float:
        return self.idle_s

    def locked(self) -> bool:
        return self.is_locked

    def focus(self) -> tuple[str, str]:
        return self.current_focus

    def tap(self, x: float, y: float) -> None:
        self.taps.append((x, y))

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.clock_val += seconds


def _keypad_lines(dx: float = 0.25, dy: float = 0.1) -> list[ScreenLine]:
    cx, cy = 0.5, 0.7
    return [
        ScreenLine(str(i), 0.99, cx + dx * ((i - 1) % 3 - 1), cy + dy * ((i - 1) // 3 - 1))
        for i in range(1, 10)
    ]


def test_preemption_idle_wait_touch_abort_and_last_ms_unlock_yield() -> None:
    probe = _FakeProbe()
    probe.idle_s = 2.0
    with pytest.raises(PreemptionError) as exc:
        wait_until_device_idle(probe, wait_ms=2000, idle_seconds=8.0, clock=lambda: probe.clock_val)
    assert exc.value.code == ErrorCode.USER_BUSY_TIMEOUT

    probe.calling = True
    probe.clock_val = 0.0
    with pytest.raises(PreemptionError) as exc_call:
        wait_until_device_idle(probe, wait_ms=1000, clock=lambda: probe.clock_val)
    assert exc_call.value.code == ErrorCode.IN_CALL

    # InteractionGuard aborts immediately on physical touch or foreground change
    probe.calling = False
    probe.clock_val = 0.0
    guard = InteractionGuard(probe, deadline=10.0, not_after=100.0, clock=lambda: probe.clock_val, wall_clock=lambda: 50.0)
    guard.guarded_tap(0.5, 0.5, expected_app="com.example.chat")
    assert probe.taps == [(0.5, 0.5)]

    probe.touches += 1
    with pytest.raises(PreemptionError) as exc_touch:
        guard.assert_untouched()
    assert exc_touch.value.code == ErrorCode.USER_TOUCH_ABORT

    # Window expiry before commit
    probe.touches = 0
    guard2 = InteractionGuard(probe, deadline=10.0, not_after=100.0, clock=lambda: probe.clock_val, wall_clock=lambda: 150.0)
    with pytest.raises(PreemptionError) as exc_exp:
        guard2.before_commit("com.example.chat")
    assert exc_exp.value.code == ErrorCode.SEND_WINDOW_EXPIRED

    # Last-millisecond unlock yield: user touches right after 2nd keypad OCR read -> ZERO digits entered
    probe = _FakeProbe()
    guard3 = InteractionGuard(probe, deadline=30.0, clock=lambda: probe.clock_val)
    entered: list[dict[str, tuple[float, float]]] = []
    reads = [0]

    def _read_lines(_top: float, _bot: float) -> list[ScreenLine]:
        reads[0] += 1
        if reads[0] == 3:
            # Right after keypad verified twice, human touches the screen!
            probe.touches += 1
        return _keypad_lines()

    with pytest.raises(PreemptionError) as exc_yield:
        guarded_unlock_yield(
            probe,
            guard3,
            read_lines=_read_lines,
            enter_digits=lambda keys: entered.append(keys),
            wake_and_dismiss=lambda: None,
        )
    assert exc_yield.value.code == ErrorCode.USER_TOUCH_ABORT
    assert entered == []

    # User already unlocked before tapping "输入密码" -> yields cleanly without tapping
    probe2 = _FakeProbe()
    guard4 = InteractionGuard(probe2, deadline=30.0, clock=lambda: probe2.clock_val)
    step = [0]

    def _read_entry(_top: float, _bot: float) -> list[ScreenLine]:
        step[0] += 1
        if step[0] == 2:
            probe2.is_locked = False  # user unlocked with fingerprint right as button appeared
            return [ScreenLine("输入密码", 0.99, 0.5, 0.85)]
        return []

    with pytest.raises(PreemptionError) as exc_unlocked:
        guarded_unlock_yield(
            probe2,
            guard4,
            read_lines=_read_entry,
            enter_digits=lambda keys: entered.append(keys),
            wake_and_dismiss=lambda: None,
        )
    assert exc_unlocked.value.code == ErrorCode.USER_TOUCH_ABORT
    assert probe2.taps == []
    assert entered == []

    # Valid keypad detection returns all 10 keys
    pad = detect_numeric_keypad(_keypad_lines())
    assert pad is not None and set(pad.keys()) == set("0123456789")


# ---------------------------------------------------------------------------
# 3. Notification banner wait/backoff & short-query collision / focus guard
# ---------------------------------------------------------------------------


def test_notification_banner_wait_and_top_header_visibility() -> None:
    probe = _FakeProbe()
    guard = InteractionGuard(probe, deadline=30.0, clock=lambda: probe.clock_val)
    frames = [
        [ScreenLine("New message from Bob", 0.98, 0.5, 0.06)],  # banner covering title
        [ScreenLine("New message from Bob", 0.98, 0.5, 0.06)],
        [ScreenLine("研发同步群(12)", 0.99, 0.45, 0.075)],      # banner gone, title visible
    ]
    idx = [0]

    def _read() -> list[ScreenLine]:
        res = frames[min(idx[0], len(frames) - 1)]
        idx[0] += 1
        return res

    target = TargetSpec("研发同步群", is_group=True)
    ok, last = wait_past_notification_banner(
        _read,
        lambda lines: title_matches_target(lines, target),
        guard=guard,
        expected_app="com.example.chat",
        max_attempts=4,
        backoff_s=1.2,
    )
    assert ok is True
    assert len(probe.waits) == 2
    assert last[0].text == "研发同步群(12)"
    assert probe.taps == []  # touched nothing while waiting!

    # Top header visible check waits until banner clears and returns search icon coordinates
    header_frames = [
        [ScreenLine("Banner toast", 0.95, 0.5, 0.07)],
        [ScreenLine("消息(3)", 0.99, 0.5, 0.075), ScreenLine("Q", 0.95, 0.72, 0.076)],
    ]
    h_idx = [0]

    def _read_top() -> list[ScreenLine]:
        res = header_frames[min(h_idx[0], len(header_frames) - 1)]
        h_idx[0] += 1
        return res

    visible, icon = wait_top_header_visible(
        _read_top, "消息", guard=guard, expected_app="com.example.chat", max_attempts=3, backoff_s=0.5
    )
    assert visible is True
    assert icon == (0.72, 0.076)


def test_short_query_collision_guard_echo_title_and_focus_transition() -> None:
    # Unique contiguous substring chosen when rivals do not contain it
    spec = TargetSpec(
        "华东交付专项架构讨论群",
        is_group=True,
        rivals=("华南交付专项架构讨论群", "华北交付专项讨论群"),
        rivals_complete=True,
    )
    short = select_collision_free_short_query(spec)
    assert short == "华东交付"

    # When a rival is a truncated prefix of the target -> refuses short query (returns None)
    ambiguous = TargetSpec(
        "华东交付专项架构讨论群",
        is_group=True,
        rivals=("华东交付专项...",),
        rivals_complete=True,
    )
    assert select_collision_free_short_query(ambiguous) is None

    # Short-query echo requires exact whole-line equality (rejects leftover/partial text)
    assert verify_short_query_echo([ScreenLine("华东交付", 0.99, 0.4, 0.07)], "华东交付") is True
    assert verify_short_query_echo([ScreenLine("华东交付专项", 0.99, 0.4, 0.07)], "华东交付") is False
    assert verify_short_query_echo([ScreenLine("华东", 0.99, 0.4, 0.07)], "华东交付") is False

    # Full-query search box echo accepts scrolled tail when rivals_complete allows relax
    assert (
        verify_search_box_echo(
            [ScreenLine("Q交付专项架构讨论群", 0.95, 0.5, 0.07)],
            "华东交付专项架构讨论群",
            allow_relax=True,
        )
        is True
    )

    # Search result section filtering ignores chat history / web results
    search_lines = [
        ScreenLine("群聊", 0.99, 0.12, 0.20),
        ScreenLine("华东交付专项架构讨论群(18)", 0.97, 0.45, 0.26),
        ScreenLine("聊天记录", 0.99, 0.12, 0.40),
        ScreenLine("华东交付专项架构讨论群", 0.97, 0.45, 0.46),
    ]
    hits = search_result_hits(search_lines, spec, allowed_sections=frozenset({"群聊"}))
    assert len(hits) == 1 and hits[0].y == 0.26

    # Truncated group row fallback + rare unreadable char matching
    trunc_lines = [
        ScreenLine("群聊", 0.99, 0.12, 0.20),
        ScreenLine("华东交付专项架构...", 0.96, 0.45, 0.26),
    ]
    thits = truncated_group_hits(trunc_lines, spec)
    assert len(thits) == 1
    assert cut_or_unreadable_match("华东交付专项架构...(18)", spec) is True

    # Focus transition fails closed if still stuck on search activity
    probe = _FakeProbe()
    probe.current_focus = ("com.example.chat", ".GlobalSearchActivity")
    guard = InteractionGuard(probe, deadline=30.0, clock=lambda: probe.clock_val)
    with pytest.raises(SearchVerificationError) as exc_focus:
        verify_search_focus_transition(
            guard,
            lambda: [ScreenLine("华东交付专项架构讨论群(18)", 0.99, 0.45, 0.075)],
            expected_app="com.example.chat",
            search_activity_fragment="GlobalSearch",
            target=spec,
            attempts=2,
            wait_s=0.1,
        )
    assert exc_focus.value.search_failure == "title"

    # Focus leaves search activity and lands on chat page with exact title -> passes
    probe.current_focus = ("com.example.chat", ".MessageListActivity")
    assert (
        verify_search_focus_transition(
            guard,
            lambda: [ScreenLine("华东交付专项架构讨论群(18)", 0.99, 0.45, 0.075)],
            expected_app="com.example.chat",
            search_activity_fragment="GlobalSearch",
            target=spec,
            attempts=2,
        )
        is True
    )


# ---------------------------------------------------------------------------
# 4. Share-sheet exit verification state machine, PhaseJournal, Lease & Batch Receipts
# ---------------------------------------------------------------------------


def test_share_sheet_exit_abandon_and_phase_journal(tmp_path: Path) -> None:
    journal = PhaseJournal("attempt_0001", root=tmp_path)
    journal.write("started")
    assert journal.phase_summary() == ("untouched", False)
    journal.write("filled", 0)
    assert journal.dirty is True
    assert journal.phase_summary() == ("filled_not_submitted", False)

    # Duplicate attempt ID must fail closed
    with pytest.raises(PreemptionError) as exc_dup:
        PhaseJournal("attempt_0001", root=tmp_path)
    assert exc_dup.value.code == ErrorCode.ATTEMPT_REUSED

    # Share dialog verification rejects attachment filename masquerading as recipient
    target = TargetSpec("研发同步群", is_group=True)
    dialog_lines = [
        ScreenLine("发送给：", 0.99, 0.25, 0.35),
        ScreenLine("研发同步群(12)", 0.98, 0.45, 0.40),
        ScreenLine("取消", 0.99, 0.30, 0.60),
        ScreenLine("发送", 0.99, 0.70, 0.60),
    ]
    dlg = verify_share_dialog(dialog_lines, target)
    assert dlg is not None and dlg.send.x == 0.70

    # Abandonment state machine backs out confirm dialog -> picker -> verified outside-share -> marks cleared
    probe = _FakeProbe()
    probe.current_focus = ("com.example.chat", ".ShareUI")
    guard = InteractionGuard(probe, deadline=30.0, clock=lambda: probe.clock_val)
    backs = [0]

    def _press_back() -> None:
        backs[0] += 1
        if backs[0] >= 2:
            probe.current_focus = ("com.example.launcher", ".Launcher")

    abandon_frames = [
        dialog_lines,                                               # confirm dialog
        [ScreenLine("Banner covering picker", 0.95, 0.5, 0.06)],    # banner waits
        [ScreenLine("选择聊天", 0.99, 0.5, 0.08)],                   # picker recognized
        [ScreenLine("Home Screen", 0.98, 0.5, 0.5)],                # back to launcher
        [ScreenLine("Home Screen", 0.98, 0.5, 0.5)],                # final risk re-check
    ]
    f_idx = [0]

    def _read_abandon() -> list[ScreenLine]:
        res = abandon_frames[min(f_idx[0], len(abandon_frames) - 1)]
        f_idx[0] += 1
        return res

    status = abandon_share_sheet(
        guard,
        _read_abandon,
        _press_back,
        target_app="com.example.chat",
        home_package="com.example.launcher",
        outside_activities=("MainActivity", "ChatActivity"),
        seen_stages={"launched", "picker", "dialog"},
        journal=journal,
        item_index=0,
    )
    assert status.exited is True
    assert status.reason == "abandoned_and_cleared"
    assert backs[0] == 2
    assert journal.phase_summary() == ("filled_not_submitted", True)

    # Post-submit share-sheet exit rejects unknown overlay app, accepts launcher or chat page
    probe.current_focus = ("com.thirdparty.overlay", ".Popup")
    st_fail = verify_share_sheet_exit(
        guard,
        lambda: [ScreenLine("Some popup", 0.99, 0.5, 0.5)],
        target_app="com.example.chat",
        home_package="com.example.launcher",
        outside_activities=("MainActivity", "ChatActivity"),
        attempts=1,
        wait_s=0.0,
    )
    assert st_fail.exited is False

    probe.current_focus = ("com.example.chat", ".ChatActivity")
    st_ok = verify_share_sheet_exit(
        guard,
        lambda: [ScreenLine("研发同步群(12)", 0.99, 0.45, 0.075)],
        target_app="com.example.chat",
        home_package="com.example.launcher",
        outside_activities=("MainActivity", "ChatActivity"),
        attempts=1,
        wait_s=0.0,
    )
    assert st_ok.exited is True

    # Modal risk signal requires both warning text and button
    assert has_modal_risk_signal([ScreenLine("操作过于频繁，请稍后再试", 0.99, 0.5, 0.5)]) is False
    assert (
        has_modal_risk_signal(
            [
                ScreenLine("操作过于频繁，请稍后再试", 0.99, 0.5, 0.5),
                ScreenLine("我知道了", 0.99, 0.5, 0.6),
            ]
        )
        is True
    )


def test_canonical_lease_reclaim_owner_and_batch_receipt_attempt_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clear_identity_cache()
    assert is_network_device_id("android", "192.0.2.10:5555") is True
    assert is_network_device_id("android", "ABC12345") is False
    assert canonical_device_id("android", "ABC12345") == "ABC12345"

    monkeypatch.setattr(
        "agent_mobile_auto.lease._query_hardware_serial",
        lambda ep: "HW-SERIAL-99" if ep == "192.0.2.10:5555" else None,
    )
    assert canonical_device_id("android", "192.0.2.10:5555") == "HW-SERIAL-99"
    assert canonical_device_id("android", "192.0.2.99:5555") is None

    # reclaim_owner allows controlled takeover of same-owner dead lease within grace window,
    # while still blocking manual locks or other owners
    now = [3000.0]
    lease_path = tmp_path / "android-HW-SERIAL-99.lease.json"
    lease_path.write_text(
        json.dumps(
            {
                "platform": "android",
                "device_id": "HW-SERIAL-99",
                "owner": "worker-a",
                "pid": 999999,
                "heartbeat_epoch": 2990.0,
                "mode": "auto",
            }
        ),
        encoding="utf-8",
    )
    l_other = DeviceLease(
        "android",
        "HW-SERIAL-99",
        owner="worker-b",
        lock_dir=tmp_path,
        heartbeat_interval=0,
        pid_checker=lambda _p: False,
        clock=lambda: now[0],
    )
    with pytest.raises(LeaseError):
        l_other.acquire(reclaim_owner="worker-b")

    l_same = DeviceLease(
        "android",
        "192.0.2.10:5555",
        owner="worker-a",
        lock_dir=tmp_path,
        heartbeat_interval=0,
        pid_checker=lambda _p: False,
        clock=lambda: now[0],
        canonicalize=True,
    )
    meta = l_same.acquire(reclaim_owner="worker-a")
    assert meta["owner"] == "worker-a"
    l_same.release()

    # Legacy alias lock in manual mode still blocks canonical acquire
    (tmp_path / "android-192.0.2.10_5555.lease.json").write_text(
        json.dumps({"mode": "manual", "owner": "human", "pid": 1, "heartbeat_epoch": 2999.0}),
        encoding="utf-8",
    )
    l_alias = DeviceLease(
        "android",
        "HW-SERIAL-99",
        lock_dir=tmp_path,
        heartbeat_interval=0,
        aliases=("192.0.2.10:5555",),
        clock=lambda: now[0],
    )
    with pytest.raises(ManualTakeoverError):
        l_alias.acquire()

    # Batch receipt with attempt_id, phase tracking, and progress file
    drv = FakeAndroidDriver("SER-B06")
    adapter = AndroidAdapter("SER-B06", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)
    progress = tmp_path / "progress.log"
    rcpt = execute_batch(
        adapter,
        [{"action": "observe"}, {"action": "tap", "locator": 'role:Button[name="Submit"]', "refresh": False}],
        receipt=True,
        attempt_id="batch_run_001",
        progress_file=progress,
    )
    assert rcpt["ok"] is True
    assert rcpt["attempt_id"] == "batch_run_001"
    assert rcpt["phase"] == "mutated"
    assert "batch_start" in progress.read_text(encoding="ascii")
    assert "batch_done:success" in progress.read_text(encoding="ascii")

    # Invalid request echoes attempt_id in error details
    with pytest.raises(InvalidArgsError) as exc_bad:
        execute_batch(adapter, [], receipt=True, attempt_id="batch_run_002")
    assert exc_bad.value.details["attempt_id"] == "batch_run_002"

    # CLI guard & MCP mobile_guard alignment
    rc = cli.main(
        [
            "guard",
            "short-query",
            "--name",
            "华东交付专项架构讨论群",
            "--group",
            "--rivals-json",
            '["华南交付专项架构讨论群"]',
            "--rivals-complete",
        ]
    )
    assert rc == 0
    g_out = json.loads(capsys.readouterr().out)
    assert g_out["data"]["short_query"] == "华东交付"

    server = MobileMcpServer(lock_dir=tmp_path / "ml", state_dir=tmp_path / "ms")
    r_mcp = server.call_tool(
        "mobile_guard",
        {
            "action": "verify_share_exit",
            "target_app": "com.example.chat",
            "home_package": "com.example.launcher",
            "foreground_package": "com.example.launcher",
            "foreground_activity": ".Launcher",
            "lines": [{"text": "Home", "score": 0.99, "x": 0.5, "y": 0.5}],
        },
    )
    assert r_mcp["isError"] is False
    assert json.loads(r_mcp["content"][0]["text"])["data"]["exited"] is True
