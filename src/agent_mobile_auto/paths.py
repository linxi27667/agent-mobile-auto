"""Cross-platform runtime directory resolution (Windows / macOS / Linux)."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

APP_DIR_NAME = "agent-mobile-auto"


def resolve_adb_exe() -> str:
    """Resolve adb executable: env override -> PATH -> bundled adbutils binary."""
    override = os.environ.get("AGENT_MOBILE_ADB_EXE", "").strip()
    if override and Path(override).is_file():
        return override
    on_path = shutil.which("adb")
    if on_path:
        return on_path
    try:
        import adbutils

        bundled = adbutils.adb_path()
        if bundled and Path(bundled).is_file():
            return str(bundled)
    except Exception:
        pass
    return "adb"


def default_data_dir() -> Path:
    """Resolve per-user runtime data directory respecting OS conventions."""
    override = os.environ.get("AGENT_MOBILE_HOME", "").strip()
    if override:
        return Path(override)

    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / APP_DIR_NAME
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    else:
        xdg = os.environ.get("XDG_STATE_HOME") or os.environ.get("XDG_DATA_HOME")
        if xdg:
            return Path(xdg) / APP_DIR_NAME
        return Path.home() / ".local" / "state" / APP_DIR_NAME

    return Path(tempfile.gettempdir()) / APP_DIR_NAME


def default_lock_dir() -> Path:
    override = os.environ.get("AGENT_MOBILE_LOCK_DIR", "").strip()
    if override:
        return Path(override)
    return default_data_dir() / "locks"


def default_state_dir() -> Path:
    override = os.environ.get("AGENT_MOBILE_STATE_DIR", "").strip()
    if override:
        return Path(override)
    return default_data_dir() / "state"


def safe_device_key(platform: str, device_id: str) -> str:
    """Create a filesystem-safe, deterministic key for (platform, device_id)."""
    clean_plat = re.sub(r"[^a-zA-Z0-9_-]+", "_", platform.strip().lower())
    clean_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", device_id.strip())
    if not clean_plat or not clean_id:
        raise ValueError("platform and device_id must be non-empty")
    return f"{clean_plat}-{clean_id}"


def default_state_path(platform: str, device_id: str, *, state_dir: Path | str | None = None) -> Path:
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    return base / f"{safe_device_key(platform, device_id)}.json"
