"""Android uiautomator2 persistent RPC backend with IME restoration and fast hierarchy dumps."""

from __future__ import annotations

import io
import re
from typing import Any

PNG_SIG = b"\x89PNG\r\n\x1a\n"

_KEY_MAP = {
    "enter": "enter",
    "return": "enter",
    "back": "back",
    "home": "home",
    "delete": "delete",
    "backspace": "delete",
    "tab": "tab",
    "escape": "back",
    "esc": "back",
    "recent": "recent",
    "menu": "menu",
    "volume_up": "volume_up",
    "volume_down": "volume_down",
    "power": "power",
    "search": "search",
}


class AndroidU2Backend:
    """Persistent uiautomator2 RPC backend bound to an explicit ADB serial."""

    def __init__(self, serial: str, command_timeout: float = 20.0) -> None:
        if not serial or not serial.strip():
            raise ValueError("serial must be a non-empty explicit ADB serial")
        import uiautomator2 as u2

        self.serial = serial.strip()
        self.command_timeout = float(command_timeout)
        self.device: Any = u2.connect(self.serial)
        self.device.settings["wait_timeout"] = self.command_timeout
        self.last_configurator_status: str | None = None
        self._configured_wait_idle_ms: int | None = None

    def shell(self, cmdargs: str | list[str], timeout: float | None = None) -> str:
        eff_timeout = self.command_timeout if timeout is None else float(timeout)
        resp = self.device.shell(cmdargs, timeout=eff_timeout)
        return (resp.output or "").strip()

    def get_accessibility_services(self) -> str:
        return self.shell(["settings", "get", "secure", "enabled_accessibility_services"])

    def get_default_ime(self) -> str:
        return self.shell(["settings", "get", "secure", "default_input_method"])

    def info(self) -> dict[str, Any]:
        return dict(self.device.info)

    def dump_hierarchy(
        self,
        compressed: bool = True,
        wait_idle_timeout: float | None = None,
    ) -> str:
        if wait_idle_timeout is not None:
            target_ms = int(wait_idle_timeout * 1000)
            if self._configured_wait_idle_ms != target_ms:
                try:
                    cfg = self.device.jsonrpc.getConfigurator()
                    cfg["waitForIdleTimeout"] = target_ms
                    self.device.jsonrpc.setConfigurator(cfg)
                    self._configured_wait_idle_ms = target_ms
                    self.last_configurator_status = f"set:{target_ms}ms"
                except Exception as exc:
                    self.last_configurator_status = f"unsupported:{type(exc).__name__}:{exc}"
        return str(self.device.dump_hierarchy(compressed=compressed))

    def screenshot_bytes(self) -> bytes:
        img = self.device.screenshot(format="pillow")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
        if not data.startswith(PNG_SIG):
            raise RuntimeError(f"u2 screenshot did not produce valid PNG (len={len(data)})")
        return data

    def tap_xy(self, x: int, y: int) -> None:
        self.device.click(int(x), int(y))

    def long_click(self, x: int, y: int, duration: float = 0.8) -> None:
        self.device.long_click(int(x), int(y), duration=float(duration))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> None:
        self.device.swipe(int(x1), int(y1), int(x2), int(y2), duration=float(duration))

    def _restore_ime(self, orig_ime: str) -> None:
        if not orig_ime or orig_ime == "null":
            return
        if self.get_default_ime() == orig_ime:
            return
        self.shell(["ime", "enable", orig_ime])
        self.shell(["ime", "set", orig_ime])
        if self.get_default_ime() != orig_ime:
            self.shell(["settings", "put", "secure", "default_input_method", orig_ime])
        restored = self.get_default_ime()
        if restored != orig_ime:
            raise RuntimeError(f"Failed to restore IME: expected {orig_ime!r}, got {restored!r}")

    def type_text(
        self,
        text: str,
        clear: bool = False,
        *,
        allow_ime_install: bool = False,
    ) -> None:
        """Type Unicode/CJK text safely while preserving user's default IME in try/finally."""
        orig_ime = self.get_default_ime()
        primary_exc: BaseException | None = None
        try:
            if self.device.is_input_ime_installed():
                self.device.send_keys(text, clear=clear)
                return

            # Prefer native UiAutomation focused set_text to avoid silent AdbKeyboard APK install
            # (which OEM ROMs like ColorOS / HyperOS block with an interactive install sheet).
            focused = self.device(focused=True)
            if focused.exists:
                if clear:
                    try:
                        focused.clear_text()
                    except Exception:
                        pass
                focused.set_text(text)
                return

            if not allow_ime_install:
                raise RuntimeError(
                    "AdbKeyboard IME not installed and no focused input field found for native set_text; "
                    "tap the input field first or install AdbKeyboard explicitly"
                )
            self.device.send_keys(text, clear=clear)
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            try:
                self._restore_ime(orig_ime)
            except Exception:
                if primary_exc is None:
                    raise

    def press_key(self, key: str) -> None:
        norm = key.strip().lower()
        mapped = _KEY_MAP.get(norm, norm)
        self.device.press(mapped)

    def foreground_app(self) -> dict[str, Any]:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
        for line in out.splitlines():
            m = re.search(r"\bu\d+\s+([a-zA-Z0-9_\.]+)/([a-zA-Z0-9_\.$]+)", line)
            if m and m.group(1).lower() != "null":
                return {"package": m.group(1), "activity": m.group(2)}
        return dict(self.device.app_current())

    def start_app(self, package: str, activity: str | None = None) -> None:
        self.device.app_start(package, activity=activity, wait=True)

    def stop_app(self, package: str) -> None:
        self.device.app_stop(package)

    def list_apps(self) -> list[dict[str, Any]]:
        pkgs = self.device.app_list()
        return [{"app_id": str(pkg)} for pkg in sorted(set(pkgs))]

    def get_clipboard(self) -> str:
        return str(self.device.clipboard or "")

    def set_clipboard(self, text: str) -> None:
        self.device.set_clipboard(text)

    def back(self) -> None:
        self.device.press("back")

    def home(self) -> None:
        self.device.press("home")

    def reconnect(self) -> None:
        import uiautomator2 as u2

        self.close()
        self.device = u2.connect(self.serial)
        self.device.settings["wait_timeout"] = self.command_timeout
        self._configured_wait_idle_ms = None

    def health_check(self) -> dict[str, Any]:
        info = self.info()
        fg = self.foreground_app()
        return {
            "ok": True,
            "backend": "u2",
            "serial": self.serial,
            "screen_on": info.get("screenOn"),
            "sdk_int": info.get("sdkInt"),
            "foreground_package": fg.get("package"),
            "default_ime": self.get_default_ime(),
        }

    def close(self) -> None:
        dev = self.device
        self.device = None
        if dev is not None:
            for attr in ("_http", "http"):
                sess = getattr(dev, attr, None)
                close_fn = getattr(sess, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
