"""Pure-stdlib ADB fallback backend for Android devices (zero on-device agent install)."""

from __future__ import annotations

import re
import subprocess
from typing import Any

from agent_mobile_auto.paths import resolve_adb_exe

PNG_SIG = b"\x89PNG\r\n\x1a\n"

_ADB_KEYCODES: dict[str, str] = {
    "enter": "KEYCODE_ENTER",
    "return": "KEYCODE_ENTER",
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "delete": "KEYCODE_DEL",
    "backspace": "KEYCODE_DEL",
    "tab": "KEYCODE_TAB",
    "escape": "KEYCODE_ESCAPE",
    "esc": "KEYCODE_ESCAPE",
    "recent": "KEYCODE_APP_SWITCH",
    "menu": "KEYCODE_MENU",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "power": "KEYCODE_POWER",
    "search": "KEYCODE_SEARCH",
}


class AndroidAdbBackend:
    """Lightweight stdlib-only ADB backend using ``exec-out`` streaming."""

    def __init__(self, serial: str, command_timeout: float = 20.0) -> None:
        if not serial or not serial.strip():
            raise ValueError("serial must be a non-empty explicit ADB serial")
        self.serial = serial.strip()
        self.command_timeout = float(command_timeout)

    def _run(self, args: list[str], *, binary: bool = False, timeout: float | None = None) -> Any:
        cmd = [resolve_adb_exe(), "-s", self.serial, *args]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=not binary,
            errors=None if binary else "ignore",
            timeout=timeout or self.command_timeout,
            check=False,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", "ignore") if binary else (res.stderr or "")
            raise RuntimeError(f"adb {' '.join(args)} failed (rc={res.returncode}): {err.strip()}")
        return res.stdout

    def shell(self, cmdargs: str | list[str], timeout: float | None = None) -> str:
        args = ["shell", cmdargs] if isinstance(cmdargs, str) else ["shell", *cmdargs]
        return str(self._run(args, binary=False, timeout=timeout)).strip()

    def info(self) -> dict[str, Any]:
        out = self.shell(["wm", "size"])
        m = re.search(r"(\d+)x(\d+)", out)
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
        sdk_raw = self.shell(["getprop", "ro.build.version.sdk"])
        sdk_int = int(sdk_raw) if sdk_raw.isdigit() else None
        return {"displayWidth": w, "displayHeight": h, "sdkInt": sdk_int}

    def dump_hierarchy(self, compressed: bool = True, wait_idle_timeout: float | None = None) -> str:
        _ = (compressed, wait_idle_timeout)
        out = self._run(["exec-out", "uiautomator", "dump", "/dev/tty"], binary=False)
        xml_start = out.find("<?xml")
        if xml_start == -1:
            xml_start = out.find("<hierarchy")
        if xml_start == -1:
            raise RuntimeError(f"ADB uiautomator dump returned no XML: {out[:200]!r}")
        xml_end = out.rfind("</hierarchy>")
        if xml_end != -1:
            return out[xml_start : xml_end + len("</hierarchy>")]
        return out[xml_start:]

    def screenshot_bytes(self) -> bytes:
        data: bytes = self._run(["exec-out", "screencap", "-p"], binary=True)
        if not data.startswith(PNG_SIG):
            raise RuntimeError(f"ADB screencap did not return valid PNG (len={len(data)})")
        return data

    def tap_xy(self, x: int, y: int) -> None:
        self.shell(["input", "tap", str(int(x)), str(int(y))])

    def long_click(self, x: int, y: int, duration: float = 0.8) -> None:
        ms = max(100, int(duration * 1000))
        self.shell(["input", "swipe", str(int(x)), str(int(y)), str(int(x)), str(int(y)), str(ms)])

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> None:
        ms = max(50, int(duration * 1000))
        self.shell(["input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(ms)])

    def type_text(self, text: str, clear: bool = False) -> None:
        if clear:
            self.shell(["input", "keyevent", "KEYCODE_MOVE_END"])
            self.shell(["input", "keyevent", *(["KEYCODE_DEL"] * 24)])
        escaped = text.replace(" ", "%s")
        self.shell(["input", "text", escaped])

    def press_key(self, key: str) -> None:
        norm = key.strip().lower()
        code = _ADB_KEYCODES.get(norm, key.strip().upper())
        self.shell(["input", "keyevent", code])

    def foreground_app(self) -> dict[str, Any]:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
        for line in out.splitlines():
            m = re.search(r"\bu\d+\s+([a-zA-Z0-9_\.]+)/([a-zA-Z0-9_\.$]+)", line)
            if m and m.group(1).lower() != "null":
                return {"package": m.group(1), "activity": m.group(2)}
        return {"package": "", "activity": ""}

    def start_app(self, package: str, activity: str | None = None) -> None:
        if activity:
            self.shell(["am", "start", "-n", f"{package}/{activity}"])
        else:
            self.shell(["monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"])

    def stop_app(self, package: str) -> None:
        self.shell(["am", "force-stop", package])

    def open_url(self, uri: str, *, package: str | None = None) -> None:
        clean = uri.strip()
        cmd = (
            ["am", "start", "--user", "0", "-a", "android.intent.action.VIEW", "-d", clean]
            if "://" in clean
            else ["am", "start", "--user", "0", "-a", clean]
        )
        if package:
            cmd.extend(["-p", package.strip()])
        self.shell(cmd)

    def list_apps(self) -> list[dict[str, Any]]:
        out = self.shell(["pm", "list", "packages"])
        pkgs = sorted(
            line.split(":", 1)[1].strip()
            for line in out.splitlines()
            if line.startswith("package:")
        )
        return [{"app_id": p} for p in pkgs]

    def back(self) -> None:
        self.press_key("back")

    def home(self) -> None:
        self.press_key("home")

    def reconnect(self) -> None:
        self._run(["reconnect"], binary=False)

    def health_check(self) -> dict[str, Any]:
        info = self.info()
        fg = self.foreground_app()
        return {
            "ok": True,
            "backend": "adb",
            "serial": self.serial,
            "sdk_int": info.get("sdkInt"),
            "foreground_package": fg.get("package"),
        }

    def close(self) -> None:
        return None
