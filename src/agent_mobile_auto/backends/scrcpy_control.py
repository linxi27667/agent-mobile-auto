"""Optional zero-video Scrcpy binary control socket for sub-15ms Android touch/key injection.

Runs ``scrcpy-server`` with ``video=false audio=false control=true`` so the phone does NO
H.264 screen encoding (zero extra GPU/battery heat) and requires NO APK installation (pushed
temporarily to ``/data/local/tmp/``). When no ``scrcpy-server`` jar is present on the host,
callers cleanly fall back to persistent uiautomator2 / adbutils socket paths.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import struct
import subprocess
import time
from pathlib import Path

from agent_mobile_auto.paths import resolve_adb_exe

# Scrcpy control message types (protocol v2.x / v3.x)
TYPE_INJECT_KEYCODE = 0
TYPE_INJECT_TOUCH_EVENT = 2

ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

POINTER_ID_GENERIC_FINGER = 0xFFFFFFFFFFFFFFFE  # -2 as uint64


def resolve_scrcpy_server_jar(explicit: str | None = None) -> Path | None:
    """Locate ``scrcpy-server`` jar from argument, env var, or installed scrcpy directory."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_path = os.environ.get("AGENT_MOBILE_SCRCPY_SERVER", "").strip()
    if env_path:
        candidates.append(Path(env_path))

    scrcpy_exe = shutil.which("scrcpy")
    if scrcpy_exe:
        parent = Path(scrcpy_exe).resolve().parent
        candidates.extend(
            [
                parent / "scrcpy-server",
                parent / "scrcpy-server.jar",
                parent.parent / "share" / "scrcpy" / "scrcpy-server",
            ]
        )

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def encode_touch_event(
    action: int,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    *,
    pointer_id: int = POINTER_ID_GENERIC_FINGER,
    pressure: float = 1.0,
) -> bytes:
    """Encode a 32-byte Scrcpy v2/v3 ``INJECT_TOUCH_EVENT`` binary packet."""
    # Fixed-point u16 pressure: 0xFFFF for down/move, 0 for up
    u16_pressure = 0 if action == ACTION_UP else max(0, min(0xFFFF, int(round(pressure * 0xFFFF))))
    return struct.pack(
        ">BBQiihhHII",
        TYPE_INJECT_TOUCH_EVENT,
        action & 0xFF,
        pointer_id & 0xFFFFFFFFFFFFFFFF,
        int(x),
        int(y),
        int(screen_width) & 0xFFFF,
        int(screen_height) & 0xFFFF,
        u16_pressure,
        0,  # action_button
        0,  # buttons
    )


def encode_keycode_event(action: int, keycode: int, *, repeat: int = 0, metastate: int = 0) -> bytes:
    """Encode a 14-byte Scrcpy ``INJECT_KEYCODE`` binary packet."""
    return struct.pack(
        ">BBiii",
        TYPE_INJECT_KEYCODE,
        action & 0xFF,
        int(keycode),
        int(repeat),
        int(metastate),
    )


class ScrcpyControlChannel:
    """Persistent control-only Scrcpy socket (no video/audio encoding, sub-15ms input)."""

    REMOTE_JAR = "/data/local/tmp/ama-scrcpy-server.jar"

    def __init__(
        self,
        serial: str,
        *,
        server_jar: Path | str | None = None,
        server_version: str | None = None,
    ) -> None:
        self.serial = serial.strip()
        self.server_jar = Path(server_jar) if server_jar else resolve_scrcpy_server_jar()
        self.server_version = (
            server_version
            or os.environ.get("AGENT_MOBILE_SCRCPY_VERSION", "").strip()
            or "3.1"
        )
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._local_port: int | None = None
        self._scid: str | None = None

    @property
    def is_available(self) -> bool:
        return self.server_jar is not None and self.server_jar.is_file()

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    @staticmethod
    def _pick_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def connect(self, timeout: float = 5.0) -> None:
        if self._sock is not None:
            return
        if not self.is_available or self.server_jar is None:
            raise RuntimeError("scrcpy-server jar not found on host")

        adb = resolve_adb_exe()
        subprocess.run(
            [adb, "-s", self.serial, "push", str(self.server_jar), self.REMOTE_JAR],
            capture_output=True,
            timeout=15,
            check=True,
        )

        scid = f"{secrets.randbits(31):08x}"
        port = self._pick_free_port()
        subprocess.run(
            [adb, "-s", self.serial, "forward", f"tcp:{port}", f"localabstract:scrcpy_{scid}"],
            capture_output=True,
            timeout=10,
            check=True,
        )
        self._local_port = port
        self._scid = scid

        cmd = [
            adb,
            "-s",
            self.serial,
            "shell",
            f"CLASSPATH={self.REMOTE_JAR}",
            "app_process",
            "/",
            "com.genymobile.scrcpy.Server",
            self.server_version,
            f"scid={scid}",
            "tunnel_forward=true",
            "video=false",
            "audio=false",
            "control=true",
            "clipboard_autosync=false",
            "send_device_meta=false",
            "send_dummy_byte=true",
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                sock.settimeout(2.0)
                dummy = sock.recv(1)
                if len(dummy) == 1:
                    sock.settimeout(5.0)
                    self._sock = sock
                    return
                sock.close()
            except OSError as exc:
                last_err = exc
                time.sleep(0.08)

        self.close()
        raise RuntimeError(f"Failed to connect to scrcpy control socket: {last_err}")

    def tap(self, x: int, y: int, screen_width: int, screen_height: int) -> None:
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(encode_touch_event(ACTION_DOWN, x, y, screen_width, screen_height))
        time.sleep(0.025)
        self._sock.sendall(encode_touch_event(ACTION_UP, x, y, screen_width, screen_height))

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        screen_width: int,
        screen_height: int,
        *,
        duration_s: float = 0.25,
        steps: int = 12,
    ) -> None:
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        n = max(2, int(steps))
        step_sleep = max(0.005, float(duration_s) / n)
        self._sock.sendall(encode_touch_event(ACTION_DOWN, x1, y1, screen_width, screen_height))
        for i in range(1, n):
            ratio = i / n
            cx = int(round(x1 + (x2 - x1) * ratio))
            cy = int(round(y1 + (y2 - y1) * ratio))
            time.sleep(step_sleep)
            self._sock.sendall(encode_touch_event(ACTION_MOVE, cx, cy, screen_width, screen_height))
        time.sleep(step_sleep)
        self._sock.sendall(encode_touch_event(ACTION_UP, x2, y2, screen_width, screen_height))

    def press_keycode(self, keycode: int) -> None:
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(encode_keycode_event(ACTION_DOWN, keycode))
        time.sleep(0.015)
        self._sock.sendall(encode_keycode_event(ACTION_UP, keycode))

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._local_port is not None:
            try:
                adb = resolve_adb_exe()
                subprocess.run(
                    [adb, "-s", self.serial, "forward", "--remove", f"tcp:{self._local_port}"],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except Exception:
                pass
            self._local_port = None
            self._scid = None
