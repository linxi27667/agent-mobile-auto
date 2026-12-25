"""Cross-platform runtime directory resolution (Windows / macOS / Linux)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

APP_DIR_NAME = "agent-mobile-auto"
MIN_MODERN_ADB_PROTO = (1, 0, 41)
_ADB_EXE_CACHE: tuple[tuple[str, str], str] | None = None


def clear_adb_exe_cache() -> None:
    """Clear the cached resolved adb executable path."""
    global _ADB_EXE_CACHE
    _ADB_EXE_CACHE = None


def _parse_adb_version(output: str) -> tuple[tuple[int, int, int], tuple[int, ...]]:
    proto = (0, 0, 0)
    tools: tuple[int, ...] = (0,)
    m_proto = re.search(r"Android Debug Bridge version\s+(\d+)\.(\d+)\.(\d+)", output)
    if m_proto:
        proto = (int(m_proto.group(1)), int(m_proto.group(2)), int(m_proto.group(3)))
    m_ver = re.search(r"(?m)^Version\s+(\d+(?:\.\d+)*)", output)
    if m_ver:
        tools = tuple(int(part) for part in m_ver.group(1).split("."))
    return proto, tools


def _probe_adb_version(exe: str, timeout: float = 3.0) -> tuple[tuple[int, int, int], tuple[int, ...]]:
    try:
        res = subprocess.run(
            [exe, "version"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return (0, 0, 0), (0,)
    out = "\n".join(part.strip() for part in (res.stdout, res.stderr) if part and part.strip())
    return _parse_adb_version(out)


def _iter_adb_candidates() -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str | Path | None) -> None:
        if not raw_path:
            return
        p = Path(raw_path)
        if not p.is_file():
            return
        norm = os.path.normcase(os.path.abspath(str(p)))
        if norm not in seen:
            seen.add(norm)
            candidates.append(str(p))

    _add(shutil.which("adb"))

    exe_name = "adb.exe" if os.name == "nt" else "adb"
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if cleaned:
            _add(Path(cleaned) / exe_name)

    try:
        import adbutils

        direct_bundled = Path(adbutils.__file__).resolve().parent / "binaries" / exe_name
        if direct_bundled.is_file():
            _add(direct_bundled)
        else:
            _add(adbutils.adb_path())
    except Exception:
        pass

    return candidates


def resolve_adb_exe() -> str:
    """Resolve modern adb executable: env override -> highest modern PATH/bundled binary."""
    global _ADB_EXE_CACHE
    override = os.environ.get("AGENT_MOBILE_ADB_EXE", "").strip()
    if override and Path(override).is_file():
        return override

    cache_key = (
        os.environ.get("AGENT_MOBILE_ADB_EXE", ""),
        os.environ.get("PATH", ""),
    )
    if _ADB_EXE_CACHE is not None and _ADB_EXE_CACHE[0] == cache_key:
        return _ADB_EXE_CACHE[1]

    candidates = _iter_adb_candidates()
    if not candidates:
        return "adb"

    best_modern: tuple[tuple[tuple[int, int, int], tuple[int, ...]], int, str] | None = None
    for idx, cand in enumerate(candidates):
        proto, tools = _probe_adb_version(cand)
        if proto >= MIN_MODERN_ADB_PROTO:
            score = (proto, tools)
            if best_modern is None or score > best_modern[0]:
                best_modern = (score, idx, cand)

    chosen = best_modern[2] if best_modern is not None else candidates[0]
    _ADB_EXE_CACHE = (cache_key, chosen)
    return chosen


def ensure_adbutils_adb_path() -> str:
    """Pin ``ADBUTILS_ADB_PATH`` to the resolved adb executable when unset."""
    exe = resolve_adb_exe()
    if not os.environ.get("ADBUTILS_ADB_PATH", "").strip() and Path(exe).is_file():
        os.environ["ADBUTILS_ADB_PATH"] = exe
    return exe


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
