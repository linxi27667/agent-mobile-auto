"""Unit tests for v0.2 ego-lite capabilities: semantic locators, learnings, dHash, tap_rel, open_url, and Code-First exec."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from agent_mobile_auto import cli
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.errors import ElementNotFoundError, InvalidArgsError
from agent_mobile_auto.learnings import (
    AppLearning,
    list_app_learnings,
    load_app_learning,
    save_app_learning,
)
from agent_mobile_auto.locators import (
    is_semantic_locator,
    parse_locator,
    resolve_locator,
    resolve_unique_locator,
)
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.runner import run_code
from agent_mobile_auto.snapshot import parse_ui_xml
from agent_mobile_auto.som import compare_frames
from tests.test_adapters_and_batch import FakeAndroidDriver

SAMPLE_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node text="Search settings" resource-id="com.android.settings:id/search_bar" class="android.widget.EditText" bounds="[40,100][1000,200]" enabled="true" clickable="true" />
  <node text="Wi-Fi" resource-id="android:id/title" class="android.widget.Button" bounds="[40,260][400,360]" enabled="true" clickable="true" />
  <node text="Bluetooth" resource-id="android:id/title" class="android.widget.Button" bounds="[40,400][400,500]" enabled="true" clickable="true" />
  <node text="Submit" resource-id="id/submit" class="android.widget.Button" bounds="[40,560][300,660]" enabled="true" clickable="true" />
</hierarchy>
"""


def _png_with_rect(draw_box: bool) -> bytes:
    img = Image.new("RGB", (320, 640), color=(250, 250, 250))
    if draw_box:
        d = ImageDraw.Draw(img)
        d.rectangle([20, 100, 300, 360], fill=(20, 120, 220))
        d.rectangle([60, 420, 260, 560], fill=(220, 50, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_semantic_locators_parse_and_resolve() -> None:
    assert is_semantic_locator('role:Button[name="Wi-Fi"]') is True
    assert is_semantic_locator('text~="blue"') is True
    assert is_semantic_locator("id:search_bar") is True
    assert is_semantic_locator("@snap-1-0001:e01") is False

    loc = parse_locator('role:Button[name~="wi"] >> nth=0')
    assert loc.role == "Button" and loc.text == "wi" and loc.exact is False and loc.nth == 0

    snap = parse_ui_xml(
        SAMPLE_XML,
        platform="android",
        device_id="DEV",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
    )
    assert resolve_unique_locator(snap, 'role:Button[name="Wi-Fi"]').ref == "e02"
    assert resolve_unique_locator(snap, 'text~="bluet"').ref == "e03"
    assert resolve_unique_locator(snap, "id:search_bar").ref == "e01"
    assert resolve_locator(snap, "role:Button >> nth=1")[0].label == "Bluetooth"

    with pytest.raises(InvalidArgsError):
        parse_locator("invalid_expr")
    with pytest.raises(ElementNotFoundError):
        resolve_unique_locator(snap, 'role:Button[name="Missing"]')


def test_app_learnings_builtin_override_and_auto_apply(tmp_path: Path) -> None:
    builtins = list_app_learnings(learnings_dir=tmp_path)
    ids = {item.app_id for item in builtins}
    assert "com.tencent.mm" in ids
    assert "com.vivo.doubleinstance" in ids

    wechat = load_app_learning("com.tencent.mm", learnings_dir=tmp_path)
    assert wechat is not None
    assert wechat.accessibility_shielded is True
    assert wechat.prefer_adb_input is True
    assert "top_search_icon" in wechat.relative_regions

    # Save user override
    custom = AppLearning(app_id="com.demo.custom", name="Demo", prefer_clipboard_input=True)
    saved_path = save_app_learning(custom, learnings_dir=tmp_path)
    assert saved_path.is_file()
    reloaded = load_app_learning("com.demo.custom", learnings_dir=tmp_path)
    assert reloaded is not None and reloaded.prefer_clipboard_input is True

    # Auto-apply on AndroidAdapter.observe()
    class HintAwareDriver(FakeAndroidDriver):
        def __init__(self, serial: str, timeout: float = 20.0) -> None:
            super().__init__(serial, timeout)
            self.fg = "com.tencent.mm"
            self._prefer_adb_input = False
            self._prefer_adb_screenshot = False

    drv = HintAwareDriver("SER-L")
    adapter = AndroidAdapter("SER-L", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)
    adapter.observe()
    assert drv._prefer_adb_input is True
    assert drv._prefer_adb_screenshot is True


def test_perceptual_frame_dhash_comparison() -> None:
    same_a = _png_with_rect(False)
    same_b = _png_with_rect(False)
    diff_c = _png_with_rect(True)

    r_same = compare_frames(same_a, same_b, threshold=3)
    assert r_same["changed"] is False
    assert r_same["hamming_distance"] == 0

    r_diff = compare_frames(same_a, diff_c, threshold=3)
    assert r_diff["changed"] is True
    assert int(r_diff["hamming_distance"]) >= 3


def test_tap_locator_tap_rel_open_url_and_code_first_exec(tmp_path: Path) -> None:
    class RichDriver(FakeAndroidDriver):
        def __init__(self, serial: str, timeout: float = 20.0) -> None:
            super().__init__(serial, timeout)
            self.xml = SAMPLE_XML
            self.fg = "com.android.settings"
            self.shot_step = 0

        def open_url(self, uri: str, *, package: str | None = None) -> None:
            self.events.append(("open_url", uri, package))

        def screenshot_bytes(self) -> bytes:
            self.shot_step += 1
            return _png_with_rect(self.shot_step > 1)

    drv = RichDriver("SER-V2")
    adapter = AndroidAdapter("SER-V2", backend_factory=lambda _s, _t: drv, lock_dir=tmp_path)

    # Semantic tap
    res_loc = adapter.tap_locator('role:Button[name="Submit"]')
    assert res_loc.ok is True
    assert res_loc.detail["locator"] == 'role:Button[name="Submit"]'
    assert ("tap", 170, 610) in drv.events

    # Normalized relative tap (0.5, 0.25) on 1080x2400 -> (540, 600)
    res_rel = adapter.tap_rel(0.5, 0.25, adapter.tracker.latest.snapshot_id)  # type: ignore[union-attr]
    assert res_rel.ok is True
    assert res_rel.detail["rel"] == [0.5, 0.25]
    assert ("tap", 540, 600) in drv.events

    with pytest.raises(InvalidArgsError):
        adapter.tap_rel(1.5, 0.2)

    # Deep link
    res_url = adapter.open_url("android.settings.WIFI_SETTINGS")
    assert res_url.ok is True
    assert ("open_url", "android.settings.WIFI_SETTINGS", None) in drv.events

    # Code-First Runner conditional execution
    code = """
snap = mobile.observe()
before = mobile.screenshot()
if snap.foreground_app == "com.android.settings":
    mobile.tap('role:Button[name="Wi-Fi"]', refresh=False)
    mobile.open_url("https://example.com")
diff = mobile.frame_changed(before)
mobile.log("done", snap.foreground_app)
result = {"app": snap.foreground_app, "changed": diff["changed"]}
"""
    exec_out = run_code(adapter, code)
    assert exec_out["ok"] is True
    assert exec_out["result"] == {"app": "com.android.settings", "changed": True}
    assert exec_out["logs"] == ["done com.android.settings"]
    assert exec_out["step_count"] >= 4


def test_cli_and_mcp_v02_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class RichDriver(FakeAndroidDriver):
        def __init__(self, serial: str, timeout: float = 20.0) -> None:
            super().__init__(serial, timeout)
            self.xml = SAMPLE_XML

        def open_url(self, uri: str, *, package: str | None = None) -> None:
            self.events.append(("open_url", uri, package))

    drv = RichDriver("SER-MCP2")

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

    # CLI learnings list
    assert cli.main(["learnings", "list"]) == 0
    l_env = json.loads(capsys.readouterr().out)
    assert l_env["ok"] is True and l_env["data"]["count"] >= 3

    # CLI exec
    assert (
        cli.main(
            [
                "exec",
                "--platform",
                "android",
                "--device",
                "SER-MCP2",
                "--lock-dir",
                str(tmp_path),
                "--state",
                str(tmp_path / "st.json"),
                "--code",
                "mobile.observe(); mobile.tap('id:search_bar', refresh=False); result = 42",
            ]
        )
        == 0
    )
    e_env = json.loads(capsys.readouterr().out)
    assert e_env["ok"] is True and e_env["data"]["result"] == 42

    # MCP mobile_exec + mobile_learnings + mobile_open_url
    server = MobileMcpServer(lock_dir=tmp_path / "locks", state_dir=tmp_path / "state")
    r_learn = server.call_tool("mobile_learnings", {"action": "show", "app_id": "com.tencent.mm"})
    assert r_learn["isError"] is False

    r_url = server.call_tool(
        "mobile_open_url",
        {"platform": "android", "device": "SER-MCP2", "url": "android.settings.WIFI_SETTINGS"},
    )
    assert r_url["isError"] is False

    r_exec = server.call_tool(
        "mobile_exec",
        {
            "platform": "android",
            "device": "SER-MCP2",
            "code": "s = mobile.observe(); result = len(s.elements)",
        },
    )
    assert r_exec["isError"] is False
    parsed = json.loads(r_exec["content"][0]["text"])
    assert parsed["data"]["result"] == 4
