"""Unit tests for cross-process DeviceLease, manual takeover, epoch invalidation, and recovery."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_mobile_auto.errors import LeaseError, ManualTakeoverError
from agent_mobile_auto.lease import (
    DeviceLease,
    clear_manual_mode,
    read_device_epoch,
    recover_device,
    set_manual_mode,
)


def test_lease_acquire_status_heartbeat_and_release(tmp_path: Path) -> None:
    now = [1000.0]
    lease = DeviceLease(
        "android",
        "SER-1",
        lock_dir=tmp_path,
        heartbeat_interval=0,
        clock=lambda: now[0],
    )
    meta = lease.acquire()
    assert meta["pid"] == os.getpid()
    assert lease.status()["active"] is True

    now[0] = 1015.0
    hb = lease.heartbeat()
    assert hb is not None and hb["heartbeat_epoch"] == 1015.0

    lease.release()
    assert lease.status()["active"] is False


def test_manual_takeover_blocks_auto_writes_and_bumps_epoch(tmp_path: Path) -> None:
    assert read_device_epoch("android", "SER-2", lock_dir=tmp_path) == 0

    meta = set_manual_mode("android", "SER-2", owner="alice", lock_dir=tmp_path)
    assert meta["mode"] == "manual"
    assert meta["epoch"] == 1
    assert read_device_epoch("android", "SER-2", lock_dir=tmp_path) == 1

    lease = DeviceLease("android", "SER-2", lock_dir=tmp_path, heartbeat_interval=0)
    with pytest.raises(ManualTakeoverError):
        lease.acquire(timeout=0.1)

    res = clear_manual_mode("android", "SER-2", lock_dir=tmp_path)
    assert res["released"] is True
    assert res["epoch"] == 2
    assert read_device_epoch("android", "SER-2", lock_dir=tmp_path) == 2

    # Now automation can acquire again
    with DeviceLease("android", "SER-2", lock_dir=tmp_path, heartbeat_interval=0) as auto:
        assert auto.status()["mode"] == "auto"


def test_dead_pid_grace_window_and_reclaim(tmp_path: Path) -> None:
    now = [2000.0]
    lease_path = tmp_path / "android-SER-3.lease.json"
    lease_path.write_text(
        '{"platform":"android","device_id":"SER-3","owner":"crashed","pid":999999,"heartbeat_epoch":1980.0,"mode":"auto"}',
        encoding="utf-8",
    )

    # Dead PID within 60s grace window -> rejected
    blocked = DeviceLease(
        "android",
        "SER-3",
        lock_dir=tmp_path,
        heartbeat_interval=0,
        stale_seconds=60.0,
        pid_checker=lambda _pid: False,
        clock=lambda: now[0],
    )
    with pytest.raises(LeaseError, match="grace window"):
        blocked.acquire(timeout=0.1)

    # Advance past grace window -> reclaimed cleanly
    now[0] = 2050.0
    meta = blocked.acquire(timeout=0.1)
    assert meta["pid"] == os.getpid()
    blocked.release()


def test_recover_device_is_scoped_and_never_kills_adb_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="reconnected", stderr="")

    monkeypatch.setattr("agent_mobile_auto.lease.resolve_adb_exe", lambda: "adb")
    monkeypatch.setattr("agent_mobile_auto.lease.subprocess.run", fake_run)
    res = recover_device("android", "SER-9", lock_dir=tmp_path)
    assert res["ok"] is True
    assert res["epoch"] == 1
    assert seen_cmds == [["adb", "-s", "SER-9", "reconnect"]]
    assert not any("kill-server" in arg for cmd in seen_cmds for arg in cmd)
