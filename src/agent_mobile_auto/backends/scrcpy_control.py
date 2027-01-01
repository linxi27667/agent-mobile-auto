"""Optional zero-video Scrcpy binary control socket for sub-15ms Android touch/key/clipboard injection.

Runs ``scrcpy-server`` with ``video=false audio=false control=true`` so the phone does NO
H.264 screen encoding (zero extra GPU/battery heat) and requires NO APK installation (pushed
temporarily to ``/data/local/tmp/``). Supports pure-control ``TYPE_SET_CLIPBOARD`` (paste with
UTF-8/CJK/newline/emoji preservation without switching system IME) and ``TYPE_GET_CLIPBOARD``
readback. When no ``scrcpy-server`` jar is present on the host, callers cleanly fall back to
persistent uiautomator2 / adbutils socket paths.
"""

from __future__ import annotations

import os
import re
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
TYPE_GET_CLIPBOARD = 8
TYPE_SET_CLIPBOARD = 9

DEVICE_MSG_CLIPBOARD = 0
DEVICE_MSG_ACK_CLIPBOARD = 1
MAX_CLIPBOARD_BYTES = 1 << 18

ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

POINTER_ID_GENERIC_FINGER = 0xFFFFFFFFFFFFFFFE  # -2 as uint64

_SCRCPY_VERSION_CACHE: dict[str, str] = {}
_SCRCPY_VERSION_RE = re.compile(r"scrcpy\s+([0-9]+(?:\.[0-9]+)+)", re.IGNORECASE)
_DIR_VERSION_RE = re.compile(r"(?:^|[-_v])(\d+\.\d+(?:\.\d+)*)(?:$|[-_])")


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


def detect_scrcpy_version(server_jar: Path | None = None, *, explicit: str | None = None) -> str:
    """Detect scrcpy protocol version: explicit > env > ``scrcpy --version`` > dir name > ``3.1``."""
    if explicit and explicit.strip():
        return explicit.strip()
    env_val = os.environ.get("AGENT_MOBILE_SCRCPY_VERSION", "").strip()
    if env_val:
        return env_val

    exe_candidates: list[Path] = []
    if server_jar is not None:
        parent = server_jar.resolve().parent
        exe_candidates.extend([parent / "scrcpy.exe", parent / "scrcpy"])
    which_exe = shutil.which("scrcpy")
    if which_exe:
        exe_candidates.append(Path(which_exe))

    seen: set[str] = set()
    for cand in exe_candidates:
        if not cand.is_file():
            continue
        cache_key = os.path.normcase(os.path.abspath(str(cand)))
        if cache_key in seen:
            continue
        seen.add(cache_key)
        cached = _SCRCPY_VERSION_CACHE.get(cache_key)
        if cached:
            return cached
        try:
            res = subprocess.run(
                [str(cand), "--version"],
                capture_output=True,
                text=True,
                errors="ignore",
                timeout=2.0,
                check=False,
            )
            combined = f"{res.stdout or ''}\n{res.stderr or ''}"
            m = _SCRCPY_VERSION_RE.search(combined)
            if m:
                version = m.group(1)
                _SCRCPY_VERSION_CACHE[cache_key] = version
                return version
        except Exception:
            continue

    if server_jar is not None:
        m = _DIR_VERSION_RE.search(server_jar.resolve().parent.name)
        if m:
            return m.group(1)

    return "3.1"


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


def encode_set_clipboard_event(text: str, *, paste: bool = True, sequence: int = 0) -> bytes:
    """Encode Scrcpy ``TYPE_SET_CLIPBOARD`` (type=9) with UTF-8 payload (preserves CJK, newlines, emoji)."""
    payload = text.encode("utf-8")
    header = struct.pack(
        ">BQBI",
        TYPE_SET_CLIPBOARD,
        int(sequence) & 0xFFFFFFFFFFFFFFFF,
        1 if paste else 0,
        len(payload),
    )
    return header + payload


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
    """Persistent control-only Scrcpy socket (no video/audio encoding, sub-15ms input & clipboard)."""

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
        self._explicit_version: str | None = (server_version or "").strip() or None
        self._resolved_version: str | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._local_port: int | None = None
        self._scid: str | None = None

    @property
    def server_version(self) -> str:
        if self._resolved_version is None:
            self._resolved_version = detect_scrcpy_version(
                self.server_jar, explicit=self._explicit_version
            )
        return self._resolved_version

    @server_version.setter
    def server_version(self, value: str | None) -> None:
        cleaned = (value or "").strip() or None
        self._explicit_version = cleaned
        self._resolved_version = cleaned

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
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            rc = self._proc.poll()
            if rc is not None:
                err_text = ""
                if self._proc.stderr is not None:
                    try:
                        err_text = (
                            self._proc.stderr.read(512).decode("utf-8", errors="replace").strip()[:300]
                        )
                    except Exception:
                        err_text = ""
                self.close()
                raise RuntimeError(f"scrcpy-server exited early (rc={rc}): {err_text}")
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

    def set_clipboard(self, text: str, *, paste: bool = True, sequence: int = 0) -> None:
        """Set Android device clipboard over Scrcpy control socket and optionally paste immediately."""
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(encode_set_clipboard_event(text, paste=paste, sequence=sequence))
        time.sleep(0.05)

    def _recv_exact(self, size: int) -> bytes:
        assert self._sock is not None
        buf = b""
        while len(buf) < size:
            chunk = self._sock.recv(size - len(buf))
            if not chunk:
                raise OSError("scrcpy control socket closed")
            buf += chunk
        return buf

    def get_clipboard(self, timeout: float = 1.0) -> str | None:
        """Read the device text clipboard; returns None when empty, non-text, or unreadable."""
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        self._sock.sendall(struct.pack(">BB", TYPE_GET_CLIPBOARD, 0))
        self._sock.settimeout(timeout)
        try:
            while True:
                kind = self._recv_exact(1)[0]
                if kind == DEVICE_MSG_ACK_CLIPBOARD:
                    self._recv_exact(8)
                    continue
                if kind != DEVICE_MSG_CLIPBOARD:
                    return None
                size = struct.unpack(">I", self._recv_exact(4))[0]
                if size > MAX_CLIPBOARD_BYTES:
                    return None
                return self._recv_exact(size).decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError):
            return None
        finally:
            self._sock.settimeout(5.0)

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
            stderr_pipe = self._proc.stderr
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            if stderr_pipe is not None:
                try:
                    stderr_pipe.close()
                except OSError:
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
