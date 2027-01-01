"""Offline tests for Android uiautomator XML hierarchy diffing and playbook selector linting."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agent_mobile_auto import cli
from agent_mobile_auto.mcp_server import MobileMcpServer
from agent_mobile_auto.uitree_audit import (
    UITREE_AUDIT_SCHEMA_VERSION,
    compile_uitree_audit_report,
    diff_android_uitree,
    lint_automation_playbook,
    parse_android_hierarchy_xml,
    render_uitree_audit_html,
)

XML_V1 = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
    <node index="0" text="" resource-id="com.demo.shop:id/toolbar" class="android.widget.LinearLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[0,80][1080,220]">
      <node index="0" text="" resource-id="com.demo.shop:id/btn_back" class="android.widget.ImageButton" package="com.demo.shop" content-desc="Navigate up" clickable="true" enabled="true" bounds="[16,96][112,192]" />
      <node index="1" text="Checkout" resource-id="com.demo.shop:id/tv_title" class="android.widget.TextView" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[140,108][500,180]" />
    </node>
    <node index="1" text="" resource-id="com.demo.shop:id/form_box" class="android.widget.LinearLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[24,260][1056,1400]">
      <node index="0" text="" resource-id="com.demo.shop:id/et_coupon" class="android.widget.EditText" package="com.demo.shop" content-desc="Coupon input" clickable="true" enabled="true" bounds="[40,300][760,420]" />
      <node index="1" text="Apply Coupon" resource-id="com.demo.shop:id/btn_coupon" class="android.widget.Button" package="com.demo.shop" content-desc="Apply coupon" clickable="true" enabled="true" bounds="[780,300][1020,420]" />
      <node index="2" text="Submit Order" resource-id="com.demo.shop:id/btn_submit" class="android.widget.Button" package="com.demo.shop" content-desc="Submit order button" clickable="true" enabled="true" bounds="[40,1200][1040,1340]" />
    </node>
  </node>
</hierarchy>
"""

XML_V2 = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
    <node index="0" text="" resource-id="com.demo.shop:id/toolbar" class="android.widget.LinearLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[0,80][1080,220]">
      <node index="0" text="" resource-id="com.demo.shop:id/btn_back" class="android.widget.ImageButton" package="com.demo.shop" content-desc="Close checkout" clickable="true" enabled="true" bounds="[16,96][112,192]" />
      <node index="1" text="Checkout" resource-id="com.demo.shop:id/tv_title" class="android.widget.TextView" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[140,108][500,180]" />
    </node>
    <node index="1" text="" resource-id="com.demo.shop:id/form_box" class="android.widget.LinearLayout" package="com.demo.shop" content-desc="" clickable="false" enabled="true" bounds="[24,260][1056,1400]">
      <node index="0" text="" resource-id="com.demo.shop:id/et_promo_code" class="android.widget.EditText" package="com.demo.shop" content-desc="Coupon input" clickable="true" enabled="true" bounds="[40,300][760,420]" />
      <node index="1" text="Submit Order" resource-id="com.demo.shop:id/btn_submit" class="android.widget.Button" package="com.demo.shop" content-desc="Submit order button" clickable="true" enabled="true" bounds="[40,1360][1040,1500]" />
      <node index="2" text="Customer Support" resource-id="com.demo.shop:id/btn_help" class="android.widget.Button" package="com.demo.shop" content-desc="Help" clickable="true" enabled="true" bounds="[40,1540][480,1640]" />
    </node>
  </node>
</hierarchy>
"""


def test_parse_and_diff_android_uitree_detects_id_desc_bounds_drifts() -> None:
    nodes_v1 = parse_android_hierarchy_xml(XML_V1)
    assert len(nodes_v1) == 8
    assert nodes_v1[0].path == "/hierarchy/FrameLayout[0]"

    identical = diff_android_uitree(XML_V1, XML_V1)
    assert identical["changed"] is False
    assert identical["drift_score"] == 0.0
    assert identical["drift_level"] == "none"

    diff = diff_android_uitree(XML_V1, XML_V2)
    assert diff["schema_version"] == UITREE_AUDIT_SCHEMA_VERSION
    assert diff["changed"] is True
    assert diff["breaking"] is True
    assert diff["drift_score"] > 0

    inv = diff["drift_inventory"]
    # 1. resource-id drift: et_coupon -> et_promo_code (matched by class + content-desc)
    assert len(inv["resource_id"]) == 1
    assert inv["resource_id"][0]["before_id"] == "com.demo.shop:id/et_coupon"
    assert inv["resource_id"][0]["after_id"] == "com.demo.shop:id/et_promo_code"
    assert inv["resource_id"][0]["severity"] == "critical"

    # 2. content-desc drift: btn_back "Navigate up" -> "Close checkout"
    assert len(inv["content_desc"]) == 1
    assert inv["content_desc"][0]["before_desc"] == "Navigate up"
    assert inv["content_desc"][0]["after_desc"] == "Close checkout"

    # 3. bounds drift: btn_submit shifted +160px down (> 24px pre-tap limit!)
    assert len(inv["bounds"]) == 1
    assert inv["bounds"][0]["resource_id"] == "com.demo.shop:id/btn_submit"
    assert inv["bounds"][0]["center_shift_px"] == 160.0
    assert inv["bounds"][0]["exceeds_pre_tap_limit"] is True

    # 4. Removed & added controls
    assert any(r["resource_id"] == "com.demo.shop:id/btn_coupon" for r in diff["removed"])
    assert any(a["resource_id"] == "com.demo.shop:id/btn_help" for a in diff["added"])


def test_lint_automation_playbook_flags_all_fragile_and_unsafe_patterns() -> None:
    diff = diff_android_uitree(XML_V1, XML_V2)
    risky_playbook = {
        "name": "checkout_flow",
        "steps": [
            {"action": "launch", "app": "com.demo.shop"},
            {"action": "tap_xy", "x": 520, "y": 360},
            {"action": "tap", "locator": "role:Button >> nth=2"},
            {"action": "tap", "ref": "e03"},
            {"action": "tap", "index": 1},
            {"action": "wait", "text": "Checkout"},
            {"action": "sleep", "seconds": 3},
            {"action": "tap", "resource_id": "com.demo.shop:id/et_coupon"},
            {"action": "tap", "content_desc": "Navigate up"},
            {"action": "tap", "text": "立即支付", "resource_id": "com.demo.shop:id/btn_submit"},
        ],
    }

    res = lint_automation_playbook(risky_playbook, uitree_diff=diff)
    assert res["passed"] is False
    assert res["lint_score"] < 40
    rules = res["counts_by_rule"]
    assert rules.get("RAW_COORDINATE_TAP", 0) >= 1
    assert rules.get("FRAGILE_UNANCHORED_INDEX", 0) >= 3
    assert rules.get("MISSING_TIMEOUT_OR_FALLBACK", 0) >= 3
    assert rules.get("HIGH_RISK_NO_HUMAN_GATE", 0) == 1
    assert rules.get("DRIFTED_SELECTOR_TARGET", 0) >= 2

    # Adding explicit human confirmation gate + clean selectors yields a passing Grade A playbook
    clean_playbook = {
        "name": "safe_checkout_flow",
        "stop_on_error": True,
        "steps": [
            {"action": "launch", "app": "com.demo.shop"},
            {"action": "wait_stable", "timeout_s": 10.0, "text": "Checkout"},
            {
                "action": "tap",
                "resource_id": "com.demo.shop:id/et_promo_code",
                "fallback": "reobserve",
            },
            {
                "action": "tap",
                "resource_id": "com.demo.shop:id/btn_submit",
                "text": "立即支付",
                "require_human_confirm": True,
                "fallback": "abort",
            },
            {"action": "assert_ui", "assertions": [{"type": "text_exists", "text": "Order Confirmed"}]},
        ],
    }
    clean = lint_automation_playbook(clean_playbook, after_xml=XML_V2, strict=True)
    assert clean["passed"] is True
    assert clean["finding_count"] == 0
    assert clean["lint_score"] == 100
    assert clean["grade"] == "A"


def test_compile_uitree_audit_report_outputs_json_and_zero_cdn_xss_safe_html(tmp_path: Path) -> None:
    out_json = tmp_path / "audit.json"
    out_html = tmp_path / "audit.html"
    playbook = [
        {"action": "tap_xy", "x": 100, "y": 200},
        {"action": "tap", "text": "Confirm Payment", "resource_id": "com.demo.shop:id/btn_submit"},
    ]
    xss_title = "Audit </script><img src=x onerror=alert(1)>"

    compiled = compile_uitree_audit_report(
        before_xml=XML_V1,
        after_xml=XML_V2,
        playbook=playbook,
        title=xss_title,
        out_json_path=out_json,
        out_html_path=out_html,
        include_html=True,
    )

    assert compiled["html_bytes"] > 0
    assert compiled["out_json_path"] == str(out_json.resolve())
    assert compiled["out_html_path"] == str(out_html.resolve())
    assert out_json.is_file()
    assert out_html.is_file()
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["ok"] is False
    assert parsed["uitree_diff"]["drift_score"] > 0
    assert parsed["playbook_lint"]["finding_count"] >= 2

    html_doc = out_html.read_text(encoding="utf-8")
    assert html_doc.startswith("<!doctype html>")
    assert not re.search(r"<script[^>]+src=", html_doc, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href=['\"]https?:", html_doc, re.IGNORECASE)
    assert not re.search(r"@import\s+url\(", html_doc, re.IGNORECASE)
    assert "</script><img src=x" not in html_doc
    assert "&lt;/script&gt;&lt;img" in html_doc
    assert "Zero-CDN Offline Audit Card" in render_uitree_audit_html(parsed)


def test_cli_and_mcp_uitree_diff_and_lint_playbook_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    v1_path = tmp_path / "v1.xml"
    v2_path = tmp_path / "v2.xml"
    pb_path = tmp_path / "playbook.json"
    out_json = tmp_path / "cli-audit.json"
    out_html = tmp_path / "cli-audit.html"

    v1_path.write_text(XML_V1, encoding="utf-8")
    v2_path.write_text(XML_V2, encoding="utf-8")
    pb_path.write_text(
        json.dumps(
            {
                "steps": [
                    {"action": "tap_xy", "x": 200, "y": 400},
                    {"action": "tap", "text": "提交订单", "resource_id": "com.demo.shop:id/et_coupon"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rc = cli.main(["uitree-diff", str(v1_path), str(v2_path), "--out-html", str(out_html)])
    assert rc == 0
    diff_env = json.loads(capsys.readouterr().out)
    assert diff_env["ok"] is True
    assert out_html.is_file()

    # Risky playbook returns exit code 1 while still emitting structured audit JSON + HTML
    rc_lint = cli.main(
        [
            "lint-playbook",
            str(pb_path),
            "--before-xml",
            str(v1_path),
            "--after-xml",
            str(v2_path),
            "--out-json",
            str(out_json),
            "--out-html",
            str(out_html),
        ]
    )
    assert rc_lint == 1
    lint_env = json.loads(capsys.readouterr().out)
    assert lint_env["ok"] is True
    assert lint_env["data"]["report"]["playbook_lint"]["passed"] is False
    assert out_json.is_file()

    # MCP server offline tools
    server = MobileMcpServer(lock_dir=tmp_path / "locks", state_dir=tmp_path / "state")
    diff_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "mobile_uitree_diff",
                "arguments": {"before_xml": XML_V1, "after_xml": XML_V2, "include_html": True},
            },
        }
    )
    assert diff_resp is not None
    assert diff_resp["result"]["isError"] is False
    diff_payload = json.loads(diff_resp["result"]["content"][0]["text"])
    assert diff_payload["ok"] is True
    assert diff_payload["data"]["report"]["uitree_diff"]["summary"]["resource_id_drifts"] == 1
    assert "Zero-CDN Offline Audit Card" in diff_payload["data"]["html"]

    lint_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "mobile_lint_playbook",
                "arguments": {
                    "playbook": str(pb_path),
                    "before_xml": str(v1_path),
                    "after_xml": str(v2_path),
                },
            },
        }
    )
    assert lint_resp is not None
    assert lint_resp["result"]["isError"] is False
    lint_payload = json.loads(lint_resp["result"]["content"][0]["text"])
    assert lint_payload["data"]["report"]["playbook_lint"]["counts_by_rule"]["HIGH_RISK_NO_HUMAN_GATE"] == 1
