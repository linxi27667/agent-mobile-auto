"""Unit tests for v0.3 zero-side-effect Daemon, SessionPool, and Scrcpy control packets."""

from __future__ import annotations

import struct
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.backends.scrcpy_control import (
    ACTION_DOWN,
    ACTION_UP,
    POINTER_ID_GENERIC_FINGER,
    TYPE_INJECT_KEYCODE,
    TYPE_INJECT_TOUCH_EVENT,
    ScrcpyControlChannel,
    encode_keycode_event,
    encode_touch_event,
)
from agent_mobile_auto.daemon import MobileDaemon, SessionPool, call_daemon, read_daemon_info
from tests.test_adapters_and_batch import FakeAndroidDriver


def test_scrcpy_binary_packet_encoding_and_unavailable_fallback(tmp_path: Path) -> None:
    pkt_down = encode_touch_event(ACTION_DOWN, 540, 1200, 1080, 2400)
    assert len(pkt_down) == 32
    msg_type, action, ptr, x, y, w, h, pressure, act_btn, btns = struct.unpack(">BBQiihhHII", pkt_down)
    assert (msg_type, action, ptr, x, y, w, h) == (
        TYPE_INJECT_TOUCH_EVENT,
        ACTION_DOWN,
        POINTER_ID_GENERIC_FINGER,
        540,
        1200,
        1080,
        2400,
    )
    assert pressure == 0xFFFF and act_btn == 0 and btns == 0

    pkt_up = encode_touch_event(ACTION_UP, 540, 1200, 1080, 2400)
    assert struct.unpack(">BBQiihhHII", pkt_up)[7] == 0

    pkt_key = encode_keycode_event(ACTION_DOWN, 4)  # KEYCODE_BACK
    assert len(pkt_key) == 14
    assert struct.unpack(">BBiii", pkt_key) == (TYPE_INJECT_KEYCODE, ACTION_DOWN, 4, 0, 0)

    chan = ScrcpyControlChannel("SER-NO-JAR", server_jar=tmp_path / "missing.jar")
    assert chan.is_available is False


def test_session_pool_reuses_warm_adapter_and_drops_cleanly(tmp_path: Path) -> None:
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

    pool = SessionPool(lock_dir=tmp_path / "locks", state_dir=tmp_path / "state", adapter_factory=factory)
    a1, _ = pool.get("android", "SER-POOL")
    a2, _ = pool.get("android", "SER-POOL")
    assert a1 is a2
    assert len(created) == 1
    assert len(pool.active_sessions()) == 1

    pool.drop("android", "SER-POOL")
    assert len(pool.active_sessions()) == 0
    pool.close_all()


def test_loopback_daemon_auth_hot_reuse_manual_lock_and_shutdown(tmp_path: Path) -> None:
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
        assert info["host"] == "127.0.0.1"
        assert info["port"] > 0

        # Unauthorized request rejected with 401
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{info['port']}/rpc",
            data=b'{"command":"health"}',
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=3.0)
        assert exc_info.value.code == 401

        # Observe + Tap via daemon reuse the exact same warm adapter
        r_obs = call_daemon(
            "observe",
            {"platform": "android", "device": "SER-D"},
            data_dir=tmp_path / "data",
        )
        assert r_obs is not None and r_obs[1] == 0
        assert r_obs[0]["data"]["via_daemon"] is True
        snap_id = r_obs[0]["data"]["snapshot_id"]

        r_tap = call_daemon(
            "tap",
            {"platform": "android", "device": "SER-D", "ref": f"@{snap_id}:e02"},
            data_dir=tmp_path / "data",
        )
        assert r_tap is not None and r_tap[1] == 0
        assert r_tap[0]["data"]["via_daemon"] is True
        assert len(created) == 1  # single warm adapter reused!

        # Manual takeover lock still blocks automated writes with exit code 2
        r_man = call_daemon(
            "lease",
            {"platform": "android", "device": "SER-D", "action": "manual"},
            data_dir=tmp_path / "data",
        )
        assert r_man is not None and r_man[1] == 0

        r_blocked = call_daemon(
            "tap",
            {"platform": "android", "device": "SER-D", "ref": f"@{snap_id}:e02"},
            data_dir=tmp_path / "data",
        )
        assert r_blocked is not None and r_blocked[1] == 2
        assert r_blocked[0]["error"]["code"] == "MANUAL_TAKEOVER"
    finally:
        daemon.stop()

    assert read_daemon_info(tmp_path / "data") is None
