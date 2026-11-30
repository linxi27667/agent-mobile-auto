"""Non-jailbroken iOS device discovery and DVT control via pymobiledevice3 (R0)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

PNG_SIG = b"\x89PNG\r\n\x1a\n"


class IosDeviceError(RuntimeError):
    """Raised when pymobiledevice3 device commands fail or binary is missing."""


def _resolve_pmd3_exe() -> str:
    exe = shutil.which("pymobiledevice3")
    if not exe:
        raise IosDeviceError(
            "pymobiledevice3 CLI not found on PATH; install with 'uv sync --extra ios' or 'pip install pymobiledevice3'"
        )
    return exe


class IosDeviceBackend:
    """Thin wrapper over pymobiledevice3 bound strictly to an explicit UDID."""

    def __init__(self, udid: str, command_timeout: float = 25.0) -> None:
        if not udid or not udid.strip():
            raise ValueError("udid must be non-empty")
        self.udid = udid.strip()
        self.command_timeout = float(command_timeout)

    @classmethod
    def list_devices(cls, timeout: float = 10.0) -> list[dict[str, Any]]:
        exe = _resolve_pmd3_exe()
        res = subprocess.run(
            [exe, "--no-color", "usbmux", "list"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            raise IosDeviceError((res.stderr or res.stdout).strip() or f"usbmux list failed (rc={res.returncode})")
        try:
            parsed = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise IosDeviceError(f"Failed to parse pymobiledevice3 usbmux list JSON: {exc}") from exc
        return [d for d in parsed if isinstance(d, dict)] if isinstance(parsed, list) else []

    def _run_json(self, args: list[str], timeout: float | None = None) -> Any:
        exe = _resolve_pmd3_exe()
        res = subprocess.run(
            [exe, "--no-color", *args],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout or self.command_timeout,
            check=False,
        )
        if res.returncode != 0:
            raise IosDeviceError((res.stderr or res.stdout).strip() or f"pmd3 failed (rc={res.returncode})")
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise IosDeviceError(f"Invalid JSON from pymobiledevice3: {exc}") from exc

    def lockdown_info(self) -> dict[str, Any]:
        data = self._run_json(["lockdown", "info", "--udid", self.udid])
        return data if isinstance(data, dict) else {}

    def apps_list(self) -> dict[str, Any]:
        data = self._run_json(["apps", "list", "--udid", self.udid])
        return data if isinstance(data, dict) else {}

    def dvt_screenshot_bytes(self) -> bytes:
        exe = _resolve_pmd3_exe()
        with tempfile.TemporaryDirectory(prefix="ama-ios-shot-") as tmp:
            out_path = Path(tmp) / "shot.png"
            res = subprocess.run(
                [exe, "--no-color", "developer", "dvt", "screenshot", "--udid", self.udid, str(out_path)],
                capture_output=True,
                text=True,
                errors="ignore",
                timeout=self.command_timeout,
                check=False,
            )
            if res.returncode != 0 or not out_path.exists():
                raise IosDeviceError((res.stderr or res.stdout).strip() or "DVT screenshot failed")
            data = out_path.read_bytes()
            if not data.startswith(PNG_SIG):
                raise IosDeviceError(f"DVT screenshot did not return valid PNG (len={len(data)})")
            return data

    def health_check(self) -> dict[str, Any]:
        try:
            info = self.lockdown_info()
            return {
                "ok": True,
                "udid": self.udid,
                "device_name": info.get("DeviceName"),
                "product_type": info.get("ProductType"),
                "ios_version": info.get("ProductVersion"),
                "password_protected": info.get("PasswordProtected"),
            }
        except IosDeviceError as exc:
            return {"ok": False, "udid": self.udid, "error": str(exc)}
