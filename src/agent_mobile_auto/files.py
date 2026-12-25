"""Explicitly targeted Android ADB file primitives (push / pull / ls / rm)."""

from __future__ import annotations

import hashlib
import posixpath
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from agent_mobile_auto.paths import resolve_adb_exe

_FORBIDDEN_RM_PATHS = frozenset(
    {
        "/",
        "/sdcard",
        "/storage",
        "/storage/emulated",
        "/storage/emulated/0",
    }
)

_LS_LINE_RE = re.compile(
    r"^([dlcbps-][rwxstST-]{9}[+@.]?)\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(.+)$"
)


def _combine_output(res: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part.strip() for part in (res.stdout, res.stderr) if part and part.strip())


def _validate_serial(serial: str) -> str:
    cleaned = str(serial or "").strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("Explicit non-empty ADB serial without whitespace is required")
    return cleaned


def _validate_remote_path(remote_path: str, *, for_rm: bool = False) -> str:
    raw = str(remote_path or "").strip()
    if not raw or not raw.startswith("/"):
        raise ValueError(f"Remote path must be an absolute POSIX path: {remote_path!r}")
    if any(ch in raw for ch in ("\r", "\n", "\0")):
        raise ValueError("Remote path contains invalid control characters")
    if ".." in raw.split("/"):
        raise ValueError(f"Remote path must not contain '..': {remote_path!r}")
    if for_rm:
        if raw != "/" and raw.endswith("/"):
            raise ValueError(f"Refusing directory-like trailing slash in rm path: {remote_path!r}")
        if any(ch in raw for ch in ("*", "?", "[", "]")):
            raise ValueError(f"Refusing wildcard characters in rm path: {remote_path!r}")
        norm = posixpath.normpath(raw)
        if norm in _FORBIDDEN_RM_PATHS:
            raise ValueError(f"Refusing protected system path in rm: {remote_path!r}")
    return raw


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def adb_files_push(
    serial: str,
    local_path: str | Path,
    remote_path: str,
    *,
    media_scan: bool = False,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Push a local file to an explicitly targeted Android device."""
    dev = _validate_serial(serial)
    remote = _validate_remote_path(remote_path)
    local = Path(local_path)
    if not local.is_file():
        return {
            "ok": False,
            "serial": dev,
            "local_path": str(local),
            "remote_path": remote,
            "error": f"Local file does not exist: {local}",
        }

    size_bytes = local.stat().st_size
    sha256 = _sha256_file(local)
    exe = resolve_adb_exe()
    parent_dir = posixpath.dirname(remote)
    if parent_dir and parent_dir != "/":
        mkdir_res = subprocess.run(
            [exe, "-s", dev, "shell", f"mkdir -p {shlex.quote(parent_dir)}"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=min(timeout, 30.0),
            check=False,
        )
        if mkdir_res.returncode != 0:
            return {
                "ok": False,
                "serial": dev,
                "local_path": str(local),
                "remote_path": remote,
                "error": _combine_output(mkdir_res) or f"mkdir -p failed (rc={mkdir_res.returncode})",
            }

    push_res = subprocess.run(
        [exe, "-s", dev, "push", str(local), remote],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(push_res)
    ok = push_res.returncode == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "serial": dev,
        "local_path": str(local),
        "remote_path": remote,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "output": out,
    }
    if ok and media_scan:
        scan_uri = f"file://{remote}"
        scan_res = subprocess.run(
            [
                exe,
                "-s",
                dev,
                "shell",
                f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote(scan_uri)}",
            ],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=min(timeout, 30.0),
            check=False,
        )
        payload["media_scan_ok"] = scan_res.returncode == 0
        payload["media_scan_output"] = _combine_output(scan_res)
    return payload


def adb_files_pull(
    serial: str,
    remote_path: str,
    local_path: str | Path,
    *,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Pull a file from an explicitly targeted Android device."""
    dev = _validate_serial(serial)
    remote = _validate_remote_path(remote_path)
    local = Path(local_path)
    local.parent.mkdir(parents=True, exist_ok=True)
    exe = resolve_adb_exe()
    pull_res = subprocess.run(
        [exe, "-s", dev, "pull", remote, str(local)],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(pull_res)
    ok = pull_res.returncode == 0 and local.is_file()
    payload: dict[str, Any] = {
        "ok": ok,
        "serial": dev,
        "remote_path": remote,
        "local_path": str(local),
        "output": out,
    }
    if ok:
        payload["size_bytes"] = local.stat().st_size
        payload["sha256"] = _sha256_file(local)
    return payload


def adb_files_ls(serial: str, remote_dir: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """List entries in a remote Android directory without glob expansion."""
    dev = _validate_serial(serial)
    remote = _validate_remote_path(remote_dir)
    q_dir = shlex.quote(remote)
    exe = resolve_adb_exe()
    res = subprocess.run(
        [exe, "-s", dev, "shell", f"if [ ! -d {q_dir} ]; then echo __AMA_MISSING__; else ls -la {q_dir}; fi"],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(res)
    if res.returncode != 0:
        return {
            "ok": False,
            "serial": dev,
            "remote_dir": remote,
            "error": out or f"ls failed (rc={res.returncode})",
        }
    if "__AMA_MISSING__" in out:
        return {
            "ok": True,
            "exists": False,
            "serial": dev,
            "remote_dir": remote,
            "count": 0,
            "items": [],
        }

    items: list[dict[str, Any]] = []
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith("total "):
            continue
        m = _LS_LINE_RE.match(s)
        if not m:
            continue
        perms, size_s, mtime_raw, raw_name = m.groups()
        name = raw_name.split(" -> ", 1)[0] if perms.startswith("l") and " -> " in raw_name else raw_name
        if name in {".", ".."}:
            continue
        items.append(
            {
                "name": name,
                "path": posixpath.join(remote.rstrip("/") or "/", name),
                "is_dir": perms.startswith("d"),
                "size_bytes": int(size_s),
                "mtime_raw": mtime_raw,
            }
        )
    return {
        "ok": True,
        "exists": True,
        "serial": dev,
        "remote_dir": remote,
        "count": len(items),
        "items": items,
    }


def adb_files_rm(
    serial: str,
    remote_path: str,
    *,
    yes: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Remove a single regular file (non-recursive) on an explicitly targeted Android device."""
    dev = _validate_serial(serial)
    remote = _validate_remote_path(remote_path, for_rm=True)
    if not yes:
        return {
            "ok": False,
            "status": "refused",
            "serial": dev,
            "remote_path": remote,
            "error": "--yes confirmation is required for files rm",
        }
    q_path = shlex.quote(remote)
    exe = resolve_adb_exe()
    cmd = (
        f"if [ ! -e {q_path} ]; then echo __AMA_MISSING__; "
        f"elif [ -d {q_path} ]; then echo __AMA_IS_DIR__; "
        f"else rm -f {q_path} && echo __AMA_DELETED__; fi"
    )
    res = subprocess.run(
        [exe, "-s", dev, "shell", cmd],
        capture_output=True,
        text=True,
        errors="ignore",
        timeout=timeout,
        check=False,
    )
    out = _combine_output(res)
    if "__AMA_DELETED__" in out and res.returncode == 0:
        return {"ok": True, "status": "deleted", "serial": dev, "remote_path": remote, "output": out}
    if "__AMA_MISSING__" in out and res.returncode == 0:
        return {"ok": True, "status": "missing", "serial": dev, "remote_path": remote, "output": out}
    if "__AMA_IS_DIR__" in out:
        return {
            "ok": False,
            "status": "refused_dir",
            "serial": dev,
            "remote_path": remote,
            "error": "Refusing to remove a directory",
            "output": out,
        }
    return {
        "ok": False,
        "status": "error",
        "serial": dev,
        "remote_path": remote,
        "error": out or f"rm failed (rc={res.returncode})",
    }
