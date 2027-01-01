"""Unit tests for unified JSON-envelope CLI and built-in stdio MCP server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_mobile_auto import cli
from agent_mobile_auto.adapters import AndroidAdapter
from agent_mobile_auto.mcp_server import TOOLS, MobileMcpServer
from tests.test_adapters_and_batch import FakeAndroidDriver


def test_cli_observe_tap_manual_lease_and_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    drv = FakeAndroidDriver("SER-CLI")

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
    state_file = tmp_path / "state.json"

    rc = cli.main(
        [
            "observe",
            "--platform",
            "android",
            "--device",
            "SER-CLI",
            "--state",
            str(state_file),
            "--lock-dir",
            str(tmp_path),
        ]
    )
    assert rc == 0
    obs_env = json.loads(capsys.readouterr().out)
    assert obs_env["ok"] is True
    snap_id = obs_env["data"]["snapshot_id"]

    # Tap using scoped ref
    rc = cli.main(
        [
            "tap",
            f"@{snap_id}:e02",
            "--platform",
            "android",
            "--device",
            "SER-CLI",
            "--state",
            str(state_file),
            "--lock-dir",
            str(tmp_path),
        ]
    )
    assert rc == 0
    tap_env = json.loads(capsys.readouterr().out)
    assert tap_env["ok"] is True
    assert tap_env["data"]["state"] == "SUCCESS"

    # Enable manual takeover -> automated tap exits with code 2 (MANUAL_TAKEOVER)
    rc = cli.main(
        ["lease", "--platform", "android", "--device", "SER-CLI", "--manual", "--lock-dir", str(tmp_path)]
    )
    assert rc == 0
    _ = capsys.readouterr()

    rc = cli.main(
        [
            "tap",
            f"@{snap_id}:e02",
            "--platform",
            "android",
            "--device",
            "SER-CLI",
            "--state",
            str(state_file),
            "--lock-dir",
            str(tmp_path),
        ]
    )
    assert rc == 2
    err_env = json.loads(capsys.readouterr().out)
    assert err_env["ok"] is False
    assert err_env["error"]["code"] == "MANUAL_TAKEOVER"


def test_mcp_server_handshake_tools_and_som_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv = FakeAndroidDriver("SER-MCP")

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

    init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "agent-mobile-auto"

    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    assert len(TOOLS) == 27
    assert len(listed["result"]["tools"]) == len(TOOLS)
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert {
        "mobile_diff_snapshots",
        "mobile_assert_ui",
        "mobile_audit_logcat",
        "mobile_files",
        "mobile_call",
        "mobile_guard",
        "mobile_wait_stable",
        "mobile_trace_report",
        "mobile_uitree_diff",
        "mobile_lint_playbook",
    } <= tool_names

    # SoM screenshot returns both JSON metadata text block and base64 image block
    shot = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "mobile_screenshot",
                "arguments": {
                    "platform": "android",
                    "device": "SER-MCP",
                    "som": True,
                    "max_width": 540,
                },
            },
        }
    )
    assert shot is not None
    res = shot["result"]
    assert res["isError"] is False
    assert len(res["content"]) == 2
    assert res["content"][0]["type"] == "text"
    assert res["content"][1]["type"] == "image"
    assert res["content"][1]["mimeType"] == "image/png"

    # Unknown method returns JSON-RPC -32601
    unknown = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "foo/bar"})
    assert unknown is not None
    assert unknown["error"]["code"] == -32601


def test_cli_wifi_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "adb_pair", lambda ep, code: {"ok": True, "output": f"paired {ep}"})
    monkeypatch.setattr(cli, "adb_connect", lambda ep: {"ok": True, "output": f"connected {ep}"})
    monkeypatch.setattr(
        cli,
        "adb_mdns_services",
        lambda wait_seconds=2.0: [{"name": "adb-demo", "service": "_adb-tls-connect._tcp", "endpoint": "10.0.0.5:39000"}],
    )

    assert cli.main(["wifi", "pair", "10.0.0.5:35000", "123456"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli.main(["wifi", "connect", "10.0.0.5:39000"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli.main(["wifi", "mdns"]) == 0
    mdns_env = json.loads(capsys.readouterr().out)
    assert mdns_env["data"]["count"] == 1

