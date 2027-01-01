"""Android uiautomator2 persistent RPC backend with IME restoration and fast hierarchy dumps."""

from __future__ import annotations

import io
import os
import re
import subprocess
from typing import Any

from agent_mobile_auto.backends.scrcpy_control import ScrcpyControlChannel
from agent_mobile_auto.paths import ensure_adbutils_adb_path, resolve_adb_exe

PNG_SIG = b"\x89PNG\r\n\x1a\n"
EMPTY_HIERARCHY_XML = (
    "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\" />"
)
ACTIVE_CALL_AUDIO_MODES = frozenset(
    {"MODE_IN_COMMUNICATION", "MODE_IN_CALL", "MODE_RINGTONE", "MODE_CALL_SCREENING"}
)
_RE_AUDIO_MODE_OWNER = re.compile(r"mAudioModeOwner\s*:.*?\bmMode=(MODE_[A-Z_]+)")
_RE_AUDIO_MODE_FALLBACK = re.compile(r"(?:^\s*Mode:\s*|\bmMode=)(MODE_[A-Z_]+)", re.MULTILINE)
_RE_WM_OVERRIDE = re.compile(r"Override size:\s*(\d+)x(\d+)")
_RE_WM_PHYSICAL = re.compile(r"Physical size:\s*(\d+)x(\d+)")


def parse_audio_mode(raw: str) -> str:
    """Parse live Android audio mode from ``dumpsys audio`` without matching historical setMode logs."""
    if not raw:
        return ""
    m = _RE_AUDIO_MODE_OWNER.search(raw)
    if m:
        return m.group(1)
    m = _RE_AUDIO_MODE_FALLBACK.search(raw)
    if m:
        return m.group(1)
    return ""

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
        ensure_adbutils_adb_path()
        self.device: Any = u2.connect(self.serial)
        self.device.settings["wait_timeout"] = self.command_timeout
        self.last_configurator_status: str | None = None
        self._configured_wait_idle_ms: int | None = None
        self._cached_ime_installed: bool | None = None
        self._prefer_adb_input: bool = False
        self._prefer_adb_screenshot: bool = False
        self._a11y_degraded: bool = False
        self._a11y_degraded_reason: str = ""
        self.last_type_method: str = ""
        self._cached_screen_size: tuple[int, int] | None = None
        self._scrcpy: ScrcpyControlChannel | None = ScrcpyControlChannel(self.serial)
        self._scrcpy_failed: bool = False
        self._prefer_scrcpy_input: bool = (
            os.environ.get("AGENT_MOBILE_PREFER_SCRCPY_INPUT", "").strip().lower() in {"1", "true", "yes"}
        )

    def enter_call_safe_mode(self, reason: str) -> None:
        """Switch session to ADB/Scrcpy-only controls when UiAutomation stalls or call is active."""
        self._a11y_degraded = True
        self._a11y_degraded_reason = reason
        self._prefer_adb_input = True
        self._prefer_adb_screenshot = True

    def clear_call_safe_mode_if_recovered(self) -> None:
        """Automatically recover normal UiAutomation observation once an active call ends."""
        if self._a11y_degraded_reason.startswith("active_call:"):
            self._a11y_degraded = False
            self._a11y_degraded_reason = ""

    def get_audio_mode(self, timeout: float = 3.0) -> str:
        if self.device is None:
            return ""
        try:
            out = self.shell("dumpsys audio | grep -m1 -E 'mAudioModeOwner|AudioMode'", timeout=timeout)
            return parse_audio_mode(out)
        except Exception:
            return ""

    def is_call_active(self) -> tuple[bool, str]:
        mode = self.get_audio_mode()
        return (mode in ACTIVE_CALL_AUDIO_MODES, mode)

    def adb_screen_size(self) -> tuple[int, int] | None:
        try:
            out = self._adb_shell(["wm", "size"], timeout=min(self.command_timeout, 5.0))
        except Exception:
            return None
        m = _RE_WM_OVERRIDE.search(out) or _RE_WM_PHYSICAL.search(out)
        if not m:
            return None
        w, h = int(m.group(1)), int(m.group(2))
        if w > 0 and h > 0:
            self._cached_screen_size = (w, h)
            return (w, h)
        return None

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
        http_timeout: float | None = None,
    ) -> str:
        if http_timeout is not None and callable(getattr(self.device, "jsonrpc_call", None)):
            bounded_timeout = float(http_timeout)
            cfg_timeout = min(5.0, bounded_timeout)
            if wait_idle_timeout is not None:
                target_ms = int(wait_idle_timeout * 1000)
                if self._configured_wait_idle_ms != target_ms:
                    try:
                        cfg = self.device.jsonrpc_call("getConfigurator", (), timeout=cfg_timeout)
                        cfg["waitForIdleTimeout"] = target_ms
                        self.device.jsonrpc_call("setConfigurator", (cfg,), timeout=cfg_timeout)
                        self._configured_wait_idle_ms = target_ms
                        self.last_configurator_status = f"set:{target_ms}ms"
                    except Exception as exc:
                        self.last_configurator_status = f"unsupported:{type(exc).__name__}:{exc}"
            settings = getattr(self.device, "settings", None) or {}
            max_depth = int(settings.get("max_depth") or 50)
            content = self.device.jsonrpc_call(
                "dumpWindowHierarchy",
                (compressed, max_depth),
                timeout=bounded_timeout,
            )
            if not content:
                return EMPTY_HIERARCHY_XML
            return str(content)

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
        if (
            not self._prefer_adb_screenshot
            and not self._a11y_degraded
            and callable(getattr(self.device, "jsonrpc_call", None))
        ):
            call_active, mode = self.is_call_active()
            if call_active:
                self.enter_call_safe_mode(f"active_call:{mode}")

        if not self._prefer_adb_screenshot and not self._a11y_degraded:
            try:
                img = self.device.screenshot(format="pillow")
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                data = buf.getvalue()
                if data.startswith(PNG_SIG):
                    return data
            except Exception:
                # Remember that u2 HTTP screenshot failed in this session to avoid repeated stalls
                self._prefer_adb_screenshot = True

        # Fast path: stream raw PNG over persistent adbutils socket (no subprocess spawn)
        adb_dev = getattr(self.device, "adb_device", None)
        if adb_dev is not None:
            try:
                raw = adb_dev.shell(["screencap", "-p"], encoding=None, timeout=self.command_timeout)
                if isinstance(raw, (bytes, bytearray)) and bytes(raw).startswith(PNG_SIG):
                    return bytes(raw)
            except Exception:
                pass

        # Last-resort fallback: direct adb exec-out subprocess
        adb = resolve_adb_exe()
        data = subprocess.check_output(
            [adb, "-s", self.serial, "exec-out", "screencap", "-p"],
            timeout=self.command_timeout,
        )
        if not data.startswith(PNG_SIG):
            raise RuntimeError(f"screenshot fallback did not produce valid PNG (len={len(data)})")
        return data

    def _adb_shell(self, args: list[str], timeout: float | None = None) -> str:
        """Execute shell command over persistent adbutils socket first, falling back to adb subprocess."""
        eff_timeout = self.command_timeout if timeout is None else float(timeout)
        try:
            resp = self.device.shell(args, timeout=eff_timeout)
            return (resp.output or "").strip()
        except Exception:
            pass
        adb = resolve_adb_exe()
        res = subprocess.run(
            [adb, "-s", self.serial, "shell", *args],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=eff_timeout,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"adb shell {' '.join(args)} failed (rc={res.returncode}): {res.stderr.strip()}")
        return (res.stdout or "").strip()

    def _screen_size(self) -> tuple[int, int]:
        if self._cached_screen_size is not None:
            return self._cached_screen_size
        if self._a11y_degraded:
            adb_sz = self.adb_screen_size()
            if adb_sz is not None:
                return adb_sz
        try:
            info = self.info()
            w = int(info.get("displayWidth") or 1080)
            h = int(info.get("displayHeight") or 2400)
            self._cached_screen_size = (w, h)
            return self._cached_screen_size
        except Exception:
            adb_sz = self.adb_screen_size()
            if adb_sz is not None:
                return adb_sz
            return (1080, 2400)

    def _try_scrcpy_tap(self, x: int, y: int) -> bool:
        if self._scrcpy_failed or self._scrcpy is None or not self._scrcpy.is_available:
            return False
        try:
            w, h = self._screen_size()
            self._scrcpy.tap(x, y, w, h)
            return True
        except Exception:
            self._scrcpy_failed = True
            self._scrcpy.close()
            return False

    def _try_scrcpy_swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float) -> bool:
        if self._scrcpy_failed or self._scrcpy is None or not self._scrcpy.is_available:
            return False
        try:
            w, h = self._screen_size()
            self._scrcpy.swipe(x1, y1, x2, y2, w, h, duration_s=duration)
            return True
        except Exception:
            self._scrcpy_failed = True
            self._scrcpy.close()
            return False

    def tap_xy(self, x: int, y: int) -> None:
        ix, iy = int(x), int(y)
        if self._prefer_scrcpy_input and self._try_scrcpy_tap(ix, iy):
            return
        if self._prefer_adb_input:
            if self._try_scrcpy_tap(ix, iy):
                return
            self._adb_shell(["input", "tap", str(ix), str(iy)])
            return
        try:
            self.device.click(ix, iy)
        except Exception:
            # App/ROM blocked UiAutomation injection (e.g. WeChat on OriginOS) -> latch fast path
            self._prefer_adb_input = True
            if self._try_scrcpy_tap(ix, iy):
                return
            self._adb_shell(["input", "tap", str(ix), str(iy)])

    def long_click(self, x: int, y: int, duration: float = 0.8) -> None:
        ix, iy = int(x), int(y)
        ms = max(200, int(float(duration) * 1000))
        if self._prefer_adb_input:
            self._adb_shell(["input", "swipe", str(ix), str(iy), str(ix), str(iy), str(ms)])
            return
        try:
            self.device.long_click(ix, iy, duration=float(duration))
        except Exception:
            self._prefer_adb_input = True
            self._adb_shell(["input", "swipe", str(ix), str(iy), str(ix), str(iy), str(ms)])

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> None:
        ix1, iy1, ix2, iy2 = int(x1), int(y1), int(x2), int(y2)
        ms = max(50, int(float(duration) * 1000))
        if self._prefer_scrcpy_input and self._try_scrcpy_swipe(ix1, iy1, ix2, iy2, float(duration)):
            return
        if self._prefer_adb_input:
            if self._try_scrcpy_swipe(ix1, iy1, ix2, iy2, float(duration)):
                return
            self._adb_shell(["input", "swipe", str(ix1), str(iy1), str(ix2), str(iy2), str(ms)])
            return
        try:
            self.device.swipe(ix1, iy1, ix2, iy2, duration=float(duration))
        except Exception:
            self._prefer_adb_input = True
            if self._try_scrcpy_swipe(ix1, iy1, ix2, iy2, float(duration)):
                return
            self._adb_shell(["input", "swipe", str(ix1), str(iy1), str(ix2), str(iy2), str(ms)])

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

    def _try_scrcpy_paste(self, text: str, *, clear: bool = False) -> bool:
        if self._scrcpy_failed or self._scrcpy is None or not self._scrcpy.is_available:
            return False
        try:
            if clear:
                self._adb_shell(["input", "keyevent", "KEYCODE_MOVE_END"])
                self._adb_shell(["input", "keyevent", *(["KEYCODE_DEL"] * 24)])
            self._scrcpy.set_clipboard(text, paste=True)
            return True
        except Exception:
            self._scrcpy_failed = True
            self._scrcpy.close()
            return False

    def _type_via_focused_or_clipboard(
        self,
        text: str,
        clear: bool,
        *,
        prefer_clipboard: bool,
    ) -> tuple[bool, Exception | None]:
        call_safe = bool(
            prefer_clipboard
            or self._prefer_adb_input
            or getattr(self, "_a11y_degraded", False)
            or self._prefer_scrcpy_input
        )
        tried_scrcpy = False

        # Native UiAutomation focused set_text (skipped when clipboard/call-safe path is preferred)
        if not call_safe:
            try:
                focused = self.device(focused=True)
                if focused.exists:
                    if clear:
                        try:
                            focused.clear_text()
                        except Exception:
                            pass
                    focused.set_text(text)
                    self.last_type_method = "u2_focused"
                    return True, None
            except Exception:
                self.enter_call_safe_mode("uiautomator_type_error")
                call_safe = True

        # Pure-control Scrcpy clipboard paste (no IME switch, no UiAutomation dependency)
        if call_safe:
            tried_scrcpy = True
            if self._try_scrcpy_paste(text, clear=clear):
                self.last_type_method = "scrcpy_clipboard"
                return True, None

        # Clipboard + KEYCODE_PASTE (279) — does not switch system IME
        clip_exc: Exception | None = None
        set_clip = getattr(self.device, "set_clipboard", None)
        if callable(set_clip):
            try:
                set_clip(text, "agent-mobile-auto")
                if clear:
                    self._adb_shell(["input", "keyevent", "KEYCODE_MOVE_END"])
                    self._adb_shell(["input", "keyevent", *(["KEYCODE_DEL"] * 24)])
                self._adb_shell(["input", "keyevent", "279"])
                self.last_type_method = "u2_clipboard"
                return True, None
            except Exception as exc:
                clip_exc = exc

        if not tried_scrcpy and self._try_scrcpy_paste(text, clear=clear):
            self.last_type_method = "scrcpy_clipboard"
            return True, None
        return False, clip_exc

    def type_text(
        self,
        text: str,
        clear: bool = False,
        *,
        allow_ime_install: bool = False,
        prefer_clipboard: bool = False,
        prefer_native_set_text: bool = False,
    ) -> None:
        """Type Unicode/CJK text safely via multi-tier fallback while preserving user's IME.

        When ``prefer_native_set_text=True`` or an active call is detected, skips IME queries and
        uses Scrcpy pure-control clipboard paste / UiAutomation ``focused.set_text`` / u2 clipboard.
        """
        self.last_type_method = ""
        if callable(getattr(self.device, "jsonrpc_call", None)):
            call_active, mode = self.is_call_active()
            if call_active:
                self.enter_call_safe_mode(f"active_call:{mode}")
                prefer_clipboard = True
                prefer_native_set_text = True

        if prefer_native_set_text:
            ok, clip_exc = self._type_via_focused_or_clipboard(
                text, clear, prefer_clipboard=prefer_clipboard
            )
            if ok:
                return
            if not allow_ime_install:
                detail = f": {clip_exc}" if clip_exc is not None else ""
                raise RuntimeError(
                    f"Unicode input failed (no focused node and clipboard paste failed{detail})"
                ) from clip_exc

        if self._cached_ime_installed is None:
            try:
                self._cached_ime_installed = bool(self.device.is_input_ime_installed())
            except Exception:
                self._cached_ime_installed = False

        if not prefer_native_set_text and self._cached_ime_installed:
            orig_ime = self.get_default_ime()
            primary_exc: BaseException | None = None
            try:
                self.device.send_keys(text, clear=clear)
                self.last_type_method = "u2_send_keys"
                return
            except BaseException as exc:
                primary_exc = exc
                raise
            finally:
                try:
                    self._restore_ime(orig_ime)
                except Exception:
                    if primary_exc is None:
                        raise

        if not prefer_native_set_text:
            ok, clip_exc = self._type_via_focused_or_clipboard(
                text, clear, prefer_clipboard=prefer_clipboard
            )
            if ok:
                return
            if not allow_ime_install:
                detail = f": {clip_exc}" if clip_exc is not None else ""
                raise RuntimeError(
                    f"Unicode input failed (no focused node and clipboard paste failed{detail})"
                ) from clip_exc

        orig_ime = self.get_default_ime()
        primary_exc_2: BaseException | None = None
        try:
            self._cached_ime_installed = None
            self.device.send_keys(text, clear=clear)
            self.last_type_method = "u2_send_keys"
        except BaseException as exc:
            primary_exc_2 = exc
            raise
        finally:
            try:
                self._restore_ime(orig_ime)
            except Exception:
                if primary_exc_2 is None:
                    raise

    def reset_toast(self) -> None:
        toast_obj = getattr(self.device, "toast", None)
        reset_fn = getattr(toast_obj, "reset", None)
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                pass

    def get_toast(self, timeout: float = 0.2, reset: bool = False) -> str:
        toast_obj = getattr(self.device, "toast", None)
        get_fn = getattr(toast_obj, "get_message", None)
        msg = ""
        if callable(get_fn):
            try:
                raw = get_fn(wait_timeout=timeout, default="")
                msg = str(raw or "")
            except Exception:
                msg = ""
        if reset:
            self.reset_toast()
        return msg

    def ensure_default_ime(self) -> str:
        cur = self.get_default_ime()
        if "AdbKeyboard" in cur or "com.github.uiautomator" in cur:
            set_ime = getattr(self.device, "set_input_ime", None)
            if callable(set_ime):
                try:
                    set_ime(False)
                except Exception:
                    pass
            cur = self.get_default_ime()
        return cur

    def press_key(self, key: str) -> None:
        norm = key.strip().lower()
        mapped = _KEY_MAP.get(norm, norm)
        adb_key = {
            "enter": "KEYCODE_ENTER",
            "back": "KEYCODE_BACK",
            "home": "KEYCODE_HOME",
            "delete": "KEYCODE_DEL",
            "tab": "KEYCODE_TAB",
            "recent": "KEYCODE_APP_SWITCH",
            "menu": "KEYCODE_MENU",
            "volume_up": "KEYCODE_VOLUME_UP",
            "volume_down": "KEYCODE_VOLUME_DOWN",
            "power": "KEYCODE_POWER",
            "search": "KEYCODE_SEARCH",
        }.get(mapped, mapped.upper())
        if self._prefer_adb_input:
            self._adb_shell(["input", "keyevent", adb_key])
            return
        try:
            self.device.press(mapped)
        except Exception:
            self._prefer_adb_input = True
            self._adb_shell(["input", "keyevent", adb_key])

    def foreground_app(self) -> dict[str, Any]:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
        for line in out.splitlines():
            m = re.search(r"\bu\d+\s+([a-zA-Z0-9_\.]+)/([a-zA-Z0-9_\.$]+)", line)
            if m and m.group(1).lower() != "null":
                return {"package": m.group(1), "activity": m.group(2)}
        return dict(self.device.app_current())

    def start_app(self, package: str, activity: str | None = None) -> None:
        if activity:
            self.shell(["am", "start", "--user", "0", "-n", f"{package}/{activity}"])
            return
        self.device.app_start(package, wait=True)
        fg = self.foreground_app().get("package") or ""
        if fg != package:
            # Fallback to explicit launcher activity when OEM ROM blocks monkey-based launch
            resolved = self.shell(["cmd", "package", "resolve-activity", "--brief", package])
            lines = [ln.strip() for ln in resolved.splitlines() if "/" in ln]
            if lines:
                self.shell(["am", "start", "--user", "0", "-n", lines[-1]])

    def stop_app(self, package: str) -> None:
        self.device.app_stop(package)

    def open_url(self, uri: str, *, package: str | None = None) -> None:
        """Open a deep link URI or Android intent action directly."""
        clean = uri.strip()
        if "://" in clean:
            cmd = ["am", "start", "--user", "0", "-a", "android.intent.action.VIEW", "-d", clean]
            if package:
                cmd.extend(["-p", package.strip()])
            self._adb_shell(cmd)
        else:
            # Support Android intent action strings like 'android.settings.WIFI_SETTINGS'
            cmd = ["am", "start", "--user", "0", "-a", clean]
            if package:
                cmd.extend(["-p", package.strip()])
            self._adb_shell(cmd)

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
        ensure_adbutils_adb_path()
        self.device = u2.connect(self.serial)
        self.device.settings["wait_timeout"] = self.command_timeout
        self._configured_wait_idle_ms = None
        self._cached_ime_installed = None
        self._prefer_adb_input = False
        self._prefer_adb_screenshot = False
        self._a11y_degraded = False
        self._a11y_degraded_reason = ""
        self.last_type_method = ""
        self._cached_screen_size = None
        self._scrcpy_failed = False

    def health_check(self) -> dict[str, Any]:
        info = self.info()
        fg = self.foreground_app()
        call_active, audio_mode = self.is_call_active()
        return {
            "ok": True,
            "backend": "u2",
            "serial": self.serial,
            "screen_on": info.get("screenOn"),
            "sdk_int": info.get("sdkInt"),
            "foreground_package": fg.get("package"),
            "default_ime": self.get_default_ime(),
            "audio_mode": audio_mode,
            "call_active": call_active,
            "a11y_degraded": self._a11y_degraded,
            "scrcpy_available": bool(self._scrcpy is not None and self._scrcpy.is_available),
        }

    def close(self) -> None:
        if self._scrcpy is not None:
            self._scrcpy.close()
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
