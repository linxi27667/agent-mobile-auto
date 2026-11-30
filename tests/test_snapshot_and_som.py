"""Unit tests for UI snapshot parsing, L1/L2 diff, pre-tap freshness, and SoM overlay."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from agent_mobile_auto.errors import ElementNotFoundError, StaleSnapshotError
from agent_mobile_auto.snapshot import (
    SnapshotTracker,
    parse_ui_xml,
    render_compact,
    render_diff,
    verify_element_still_valid,
)
from agent_mobile_auto.som import compress_screenshot, render_som_overlay

ANDROID_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" enabled="true" clickable="false">
    <node index="0" text="Search settings" resource-id="com.android.settings:id/search_bar" class="android.widget.EditText" bounds="[40,120][1040,240]" enabled="true" clickable="true" />
    <node index="1" text="Wi-Fi" resource-id="android:id/title" class="android.widget.TextView" bounds="[60,300][400,380]" enabled="true" clickable="true" />
    <node index="2" text="Connected" resource-id="android:id/summary" class="android.widget.TextView" bounds="[60,385][400,440]" enabled="true" clickable="false" />
    <node index="3" text="" content-desc="More options" resource-id="com.android.settings:id/more" class="android.widget.ImageButton" bounds="[960,120][1060,220]" enabled="true" clickable="true" />
  </node>
</hierarchy>
"""

ANDROID_XML_SHIFTED = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" enabled="true" clickable="false">
    <node index="0" text="Banner" resource-id="com.android.settings:id/banner" class="android.widget.TextView" bounds="[40,60][1040,110]" enabled="true" clickable="false" />
    <node index="1" text="Search settings" resource-id="com.android.settings:id/search_bar" class="android.widget.EditText" bounds="[40,120][1040,240]" enabled="true" clickable="true" />
    <node index="2" text="Wi-Fi" resource-id="android:id/title" class="android.widget.TextView" bounds="[60,300][400,380]" enabled="true" clickable="true" />
    <node index="3" text="Connected" resource-id="android:id/summary" class="android.widget.TextView" bounds="[60,385][400,440]" enabled="true" clickable="false" />
  </node>
</hierarchy>
"""

IOS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Settings" x="0" y="0" width="390" height="844" visible="true" enabled="true">
    <XCUIElementTypeWindow type="XCUIElementTypeWindow" x="0" y="0" width="390" height="844" visible="true" enabled="true">
      <XCUIElementTypeSearchField type="XCUIElementTypeSearchField" name="Search" label="Search" value="" x="16" y="60" width="358" height="36" visible="true" enabled="true" />
      <XCUIElementTypeCell type="XCUIElementTypeCell" name="General" label="General" x="0" y="120" width="390" height="44" visible="true" enabled="true" />
      <XCUIElementTypeButton type="XCUIElementTypeButton" name="HiddenBtn" label="Hidden" x="10" y="200" width="80" height="30" visible="false" enabled="true" />
    </XCUIElementTypeWindow>
  </XCUIElementTypeApplication>
</AppiumAUT>
"""


def _dummy_png(width: int = 1080, height: int = 2400) -> bytes:
    img = Image.new("RGB", (width, height), color=(245, 245, 245))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_android_parse_compact_and_find() -> None:
    snap = parse_ui_xml(
        ANDROID_XML,
        platform="android",
        device_id="DEV01",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
    )
    assert len(snap.elements) == 4
    assert snap.elements[0].role == "TextField"
    assert snap.elements[0].ref == "e01"
    assert snap.elements[3].label == "More options"

    compact_all = render_compact(snap, interactive_only=False)
    compact_i = render_compact(snap, interactive_only=True)
    assert '"Connected"' in compact_all
    assert '"Connected"' not in compact_i
    assert '"Wi-Fi"' in compact_i

    matches = snap.find(text="wi-fi", role="Text", interactive_only=True)
    assert len(matches) == 1
    assert matches[0].ref == "e02"


def test_ios_parse_filters_invisible_and_normalizes_roles() -> None:
    snap = parse_ui_xml(
        IOS_XML,
        platform="ios",
        device_id="UDID-1",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.apple.Preferences",
        screen_size=(390, 844),
    )
    assert len(snap.elements) == 2
    assert snap.elements[0].role == "SearchField"
    assert snap.elements[1].role == "Cell"


def test_l2_diff_tracks_renumbered_refs_across_serialization() -> None:
    tracker = SnapshotTracker(device_id="DEV01", platform="android")
    s1, _ = tracker.capture(ANDROID_XML, foreground_app="com.android.settings", screen_size=(1080, 2400))

    # Persist and reload as if a new CLI process started
    reloaded = SnapshotTracker.from_state_dict(tracker.to_state_dict())
    s2, diff_txt = reloaded.capture(
        ANDROID_XML_SHIFTED,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
        mode="diff",
    )
    assert s2.snapshot_id == "snap-1-0002"
    assert "+ [e01] Text \"Banner\"" in diff_txt
    assert "(was [e01])" in diff_txt
    assert '- [e04] Button "More options"' in diff_txt
    assert render_diff(s1, s1).endswith("(no UI changes)")


def test_verify_element_still_valid_catches_drift_app_change_and_overlay() -> None:
    base = parse_ui_xml(
        ANDROID_XML,
        platform="android",
        device_id="DEV01",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
    )
    # Identical passes
    verify_element_still_valid(base, base, ref="e02")

    # Unknown ref raises ElementNotFoundError
    with pytest.raises(ElementNotFoundError):
        verify_element_still_valid(base, base, ref="e99")

    # Foreground app switch raises StaleSnapshotError
    diff_app = parse_ui_xml(
        ANDROID_XML,
        platform="android",
        device_id="DEV01",
        snapshot_id="live",
        generation=1,
        foreground_app="com.other.app",
        screen_size=(1080, 2400),
    )
    with pytest.raises(StaleSnapshotError, match="Foreground app changed"):
        verify_element_still_valid(base, diff_app, ref="e02")

    # Center drift > 24px raises StaleSnapshotError
    moved_xml = ANDROID_XML.replace("[60,300][400,380]", "[60,360][400,440]")
    moved = parse_ui_xml(
        moved_xml,
        platform="android",
        device_id="DEV01",
        snapshot_id="live",
        generation=1,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
    )
    with pytest.raises(StaleSnapshotError, match="shifted"):
        verify_element_still_valid(base, moved, ref="e02")

    # New overlay covering target raises StaleSnapshotError
    overlay_xml = ANDROID_XML.replace(
        "</node>\n</hierarchy>",
        '  <node index="9" text="Popup" resource-id="dlg" class="android.widget.Button" bounds="[0,250][1080,500]" enabled="true" clickable="true" />\n  </node>\n</hierarchy>',
    )
    occluded = parse_ui_xml(
        overlay_xml,
        platform="android",
        device_id="DEV01",
        snapshot_id="live",
        generation=1,
        foreground_app="com.android.settings",
        screen_size=(1080, 2400),
    )
    with pytest.raises(StaleSnapshotError, match="occluded"):
        verify_element_still_valid(base, occluded, ref="e02")


def test_som_overlay_scales_retina_and_compresses() -> None:
    snap = parse_ui_xml(
        IOS_XML,
        platform="ios",
        device_id="UDID-1",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.apple.Preferences",
        screen_size=(390, 844),  # logical points
    )
    # 3x Retina screenshot (1170x2532) downscaled to max_width=585
    raw_png = _dummy_png(1170, 2532)
    som_png, marks = render_som_overlay(
        raw_png,
        snap,
        interactive_only=True,
        max_width=585,
        image_format="PNG",
    )
    assert len(marks) == 2
    with Image.open(io.BytesIO(som_png)) as im:
        assert im.size == (585, 1266)
    # Bounds of General cell (0,120,390,164) scaled by 585/390 = 1.5 -> (0,180,585,246)
    assert marks[1]["pixel_bounds"] == [0, 180, 585, 246]

    webp = compress_screenshot(raw_png, max_width=390, image_format="WEBP", quality=80)
    assert webp[:4] == b"RIFF"


def test_android_filters_systemui_noise_aggregates_container_text_and_tolerates_index_shift() -> None:
    xml_v1 = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node text="08:30" package="com.android.systemui" class="android.widget.TextView" bounds="[0,0][120,60]" enabled="true" clickable="false" />
  <node text="12.5KB/s" package="com.android.systemui" class="android.widget.TextView" bounds="[700,0][820,60]" enabled="true" clickable="false" />
  <node text="" resource-id="id/row_wechat" package="com.example.app" class="android.widget.LinearLayout" bounds="[40,300][1000,450]" enabled="true" clickable="true">
    <node text="WeChat" package="com.example.app" class="android.widget.TextView" bounds="[60,320][300,380]" enabled="true" clickable="false" />
    <node text="Primary" package="com.example.app" class="android.widget.TextView" bounds="[60,390][300,430]" enabled="true" clickable="false" />
  </node>
</hierarchy>
"""
    snap1 = parse_ui_xml(
        xml_v1,
        platform="android",
        device_id="DEV01",
        snapshot_id="snap-1-0001",
        generation=1,
        foreground_app="com.example.app",
        screen_size=(1080, 2400),
    )
    # SystemUI non-clickable status bar nodes are filtered out; clickable container inherits descendant text
    assert all("08:30" not in el.label and "KB/s" not in el.label for el in snap1.elements)
    row = snap1.elements[0]
    assert row.role == "Button"
    assert row.label == "WeChat | Primary"

    # Insert an unrelated banner before the row so its ref shifts from e01 -> e02,
    # while its semantic_key and bounds stay identical -> verify_element_still_valid passes
    xml_v2 = xml_v1.replace(
        '<node text="" resource-id="id/row_wechat"',
        '<node text="Notice" package="com.example.app" class="android.widget.TextView" bounds="[40,100][1000,160]" enabled="true" clickable="false" />\n  <node text="" resource-id="id/row_wechat"',
    )
    snap2 = parse_ui_xml(
        xml_v2,
        platform="android",
        device_id="DEV01",
        snapshot_id="live",
        generation=1,
        foreground_app="com.example.app",
        screen_size=(1080, 2400),
    )
    assert snap2.elements[0].label == "Notice"
    assert snap2.elements[1].label == "WeChat | Primary"
    verify_element_still_valid(snap1, snap2, ref="e01")

