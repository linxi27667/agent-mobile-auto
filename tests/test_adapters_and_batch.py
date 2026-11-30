"""Unit tests for AndroidAdapter, IosAdapter, scoped refs, NEEDS_REVIEW, and batch pipelines."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agent_mobile_auto.adapters import AndroidAdapter, IosAdapter
from agent_mobile_auto.backends.ios_wda import signing_expiry_warning, write_port_owner
from agent_mobile_auto.engine import execute_batch
from agent_mobile_auto.errors import (
    InvalidArgsError,
    PortOwnershipError,
    StaleSnapshotError,
    UncertainActionError,
    UnsupportedActionError,
    WaitTimeoutError,
)
from agent_mobile_auto.lease import bump_device_epoch
from agent_mobile_auto.protocol import parse_scoped_ref

SAMPLE_ANDROID_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node text="Search" resource-id="id/search" class="android.widget.EditText" bounds="[40,100][1000,200]" enabled="true" clickable="true" />
  <node text="Submit" resource-id="id/submit" class="android.widget.Button" bounds="[40,260][300,360]" enabled="true" clickable="true" />
</hierarchy>
"""


class FakeAndroidDriver:
    def __init__(self, serial: str, timeout: float = 20.0) -> None:
        self.serial = serial
        self.timeout = timeout
        self.xml = SAMPLE_ANDROID_XML
        self.fg = "com.example.app"
        self.events: list[tuple[Any, ...]] = []
        self.fail_tap_with: Exception | None = None

    def info(self) -> dict[str, Any]:
        return {"displayWidth": 1080, "displayHeight": 2400, "screenOn": True, "sdkInt": 35}

    def foreground_app(self) -> dict[str, Any]:
        return {"package": self.fg, "activity": ".MainActivity"}

    def dump_hierarchy(self, compressed: bool = True, wait_idle_timeout: float | None = None) -> str:
        return self.xml

    def screenshot_bytes(self) -> bytes:
        img = Image.new("RGB", (1080, 2400), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def tap_xy(self, x: int, y: int) -> None:
        if self.fail_tap_with is not None:
            raise self.fail_tap_with
        self.events.append(("tap", x, y))

    def long_click(self, x: int, y: int, duration: float = 0.8) -> None:
        self.events.append(("long_press", x, y, duration))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> None:
        self.events.append(("swipe", x1, y1, x2, y2))

    def type_text(self, text: str, clear: bool = False) -> None:
        self.events.append(("type", text, clear))

    def press_key(self, key: str) -> None:
        self.events.append(("key", key))

    def start_app(self, pkg: str, activity: str | None = None) -> None:
        self.fg = pkg
        self.events.append(("launch", pkg, activity))

    def stop_app(self, pkg: str) -> None:
        self.events.append(("stop", pkg))

    def list_apps(self) -> list[dict[str, Any]]:
        return [{"app_id": "com.example.app"}]

    def home(self) -> None:
        self.events.append(("home",))

    def back(self) -> None:
        self.events.append(("back",))

    def reconnect(self) -> None:
        self.events.append(("reconnect",))

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "backend": "fake-u2", "serial": self.serial}

    def close(self) -> None:
        self.events.append(("close",))


def test_parse_scoped_ref_enforces_snapshot_binding() -> None:
    assert parse_scoped_ref("@snap-1-0001:e02") == ("snap-1-0001", "e02")
    assert parse_scoped_ref("snap-1-0001:e02") == ("snap-1-0001", "e02")
    assert parse_scoped_ref("e02", "snap-1-0001") == ("snap-1-0001", "e02")

    with pytest.raises(InvalidArgsError):
        parse_scoped_ref("e02")
    with pytest.raises(InvalidArgsError):
        parse_scoped_ref("@snap-1-0001:e02", "snap-1-0009")


def test_android_adapter_epoch_invalidation_and_needs_review(tmp_path: Path) -> None:
    drv = FakeAndroidDriver("SER-A")
    adapter = AndroidAdapter(
        "SER-A",
        backend_factory=lambda _s, _t: drv,
        lock_dir=tmp_path,
    )
    snap, rendered = adapter.observe(mode="compact")
    assert snap.snapshot_id == "snap-1-0001"
    assert '"Submit"' in rendered

    # Normal tap succeeds
    res = adapter.tap("e02", snap.snapshot_id)
    assert res.ok is True
    assert res.state == "SUCCESS"
    assert ("tap", 170, 310) in drv.events

    # Ambiguous network timeout returns NEEDS_REVIEW and invalidates snapshot
    drv.fail_tap_with = TimeoutError("read timed out")
    uncertain = adapter.tap("e02", snap.snapshot_id)
    assert uncertain.ok is False
    assert uncertain.state == "NEEDS_REVIEW"
    drv.fail_tap_with = None
    with pytest.raises(StaleSnapshotError):
        adapter.tap("e02", snap.snapshot_id)

    # Re-observe, then bump epoch externally -> snapshot becomes stale
    snap2, _ = adapter.observe()
    bump_device_epoch("android", "SER-A", reason="manual_takeover", lock_dir=tmp_path)
    with pytest.raises(StaleSnapshotError, match="lease epoch"):
        adapter.tap("e02", snap2.snapshot_id)


def test_android_wait_for_and_batch_pipeline(tmp_path: Path) -> None:
    drv = FakeAndroidDriver("SER-B")
    adapter = AndroidAdapter("SER-B", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    with pytest.raises(WaitTimeoutError):
        adapter.wait_for(text="NonExistent", timeout_s=0.15, interval_s=0.05)

    batch_res = execute_batch(
        adapter,
        [
            {"action": "observe", "mode": "compact"},
            {"action": "tap", "ref": "@latest:e01"},
            {"action": "type", "text": "hello 世界", "clear": True},
            {"action": "tap", "ref": "@latest:e02"},
            {"action": "wait", "text": "Submit", "timeout_s": 1.0},
            {"action": "press_key", "key": "enter"},
        ],
    )
    assert batch_res["ok"] is True
    assert batch_res["completed"] == 6
    assert ("type", "hello 世界", True) in drv.events
    assert ("key", "enter") in drv.events


class FakeIosDevice:
    def lockdown_info(self) -> dict[str, Any]:
        return {"ProductVersion": "17.5", "DeviceName": "Test iPhone"}

    def apps_list(self) -> dict[str, Any]:
        return {"com.apple.Preferences": {"CFBundleDisplayName": "Settings"}}

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "ios_version": "17.5"}


class FakeIosWda:
    def __init__(self, status_val: dict[str, Any]) -> None:
        self._status = status_val
        self.events: list[tuple[Any, ...]] = []

    def status(self) -> dict[str, Any]:
        return {"value": self._status}

    def ensure_session(self) -> str:
        return "sess-1"

    def window_size(self) -> tuple[int, int]:
        return (390, 844)

    def active_app_info(self) -> dict[str, Any]:
        return {"bundleId": "com.apple.Preferences"}

    def source_xml(self) -> str:
        return (
            '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="390" height="844">'
            '<XCUIElementTypeButton type="XCUIElementTypeButton" name="OK" label="OK" x="10" y="20" width="80" height="40" visible="true" enabled="true" />'
            "</XCUIElementTypeApplication>"
        )

    def tap(self, x: int, y: int) -> None:
        raise UncertainActionError("WDA POST dropped")

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "ready": True}

    def close(self) -> None:
        pass


def test_ios_port_ownership_back_unsupported_and_signing_warning(tmp_path: Path) -> None:
    # Port bound to another UDID -> fail closed
    write_port_owner(8100, "OTHER-UDID", state_dir=tmp_path)
    adapter_conflict = IosAdapter(
        "MY-UDID",
        port=8100,
        device_backend=FakeIosDevice(),  # type: ignore[arg-type]
        wda_backend=FakeIosWda({"ready": True, "os": {"version": "17.5"}}),  # type: ignore[arg-type]
        state_dir=tmp_path,
        lock_dir=tmp_path,
    )
    with pytest.raises(PortOwnershipError):
        adapter_conflict.connect()

    # Bind port to MY-UDID, but OS version mismatches -> fail closed
    write_port_owner(8101, "MY-UDID", state_dir=tmp_path)
    adapter_ver_mismatch = IosAdapter(
        "MY-UDID",
        port=8101,
        device_backend=FakeIosDevice(),  # type: ignore[arg-type]
        wda_backend=FakeIosWda({"ready": True, "os": {"version": "16.0"}}),  # type: ignore[arg-type]
        state_dir=tmp_path,
        lock_dir=tmp_path,
    )
    with pytest.raises(PortOwnershipError, match="iOS 16.0"):
        adapter_ver_mismatch.connect()

    # Valid binding -> back() explicitly raises UnsupportedActionError; uncertain tap -> NEEDS_REVIEW
    adapter_ok = IosAdapter(
        "MY-UDID",
        port=8101,
        device_backend=FakeIosDevice(),  # type: ignore[arg-type]
        wda_backend=FakeIosWda({"ready": True, "os": {"version": "17.5"}}),  # type: ignore[arg-type]
        state_dir=tmp_path,
        lock_dir=tmp_path,
    )
    adapter_ok.connect()
    with pytest.raises(UnsupportedActionError):
        adapter_ok.back()
    snap, _ = adapter_ok.observe()
    res = adapter_ok.tap("e01", snap.snapshot_id)
    assert res.state == "NEEDS_REVIEW"

    # Signing expiry warning
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    warn = signing_expiry_warning("2026-12-01T00:00:00Z", now=now, warn_hours=24.0)
    assert warn["warning"] is True
    assert warn["expired"] is False
    assert warn["remaining_hours"] == 12.0


def test_android_empty_tree_fast_pre_tap_still_catches_app_switch(tmp_path: Path) -> None:
    drv = FakeAndroidDriver("SER-SHIELD")
    drv.xml = "<hierarchy rotation='0'></hierarchy>"
    adapter = AndroidAdapter("SER-SHIELD", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    snap, _ = adapter.observe()
    assert snap.elements == []
    # Same foreground app -> fast path succeeds without re-dumping empty XML
    ok_res = adapter.tap_xy(100, 200, snap.snapshot_id)
    assert ok_res.ok is True

    # Foreground app switches away -> still fails closed with StaleSnapshotError
    drv.fg = "com.other.launcher"
    with pytest.raises(StaleSnapshotError, match="Foreground app changed"):
        adapter.tap_xy(100, 200, snap.snapshot_id)

