"""Cross-process exclusive device lease, heartbeat sidecar, manual takeover, and epoch invalidation."""

from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from filelock import FileLock, Timeout

from agent_mobile_auto.errors import LeaseError, ManualTakeoverError
from agent_mobile_auto.paths import default_lock_dir, resolve_adb_exe, safe_device_key

if sys.platform == "win32":
    from ctypes import wintypes

LeaseMode = Literal["auto", "manual"]
DEFAULT_HEARTBEAT_INTERVAL = 10.0
DEFAULT_STALE_SECONDS = 60.0

_NETWORK_ID_RE = re.compile(r"(:\d{1,5}$)|(\._adb(-tls-connect)?\._tcp)", re.IGNORECASE)
_IDENTITY_TTL_SECONDS = 30.0
_IDENTITY_CACHE: dict[str, tuple[float, str]] = {}
_IDENTITY_LOCK = threading.Lock()


def clear_identity_cache() -> None:
    """Clear cached hardware serial mappings (useful in tests or after USB/Wi-Fi switches)."""
    with _IDENTITY_LOCK:
        _IDENTITY_CACHE.clear()


def _query_hardware_serial(device_id: str) -> str | None:
    """Read ``ro.serialno`` through one explicit connection; returns None when unreachable."""
    try:
        res = subprocess.run(
            [resolve_adb_exe(), "-s", device_id, "shell", "getprop ro.serialno"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = (res.stdout or "").strip()
    return value if res.returncode == 0 and re.fullmatch(r"[A-Za-z0-9_.-]{4,64}", value) else None


def is_network_device_id(platform: str, device_id: str) -> bool:
    """Return True when an Android device ID is a network/mDNS endpoint rather than a hardware serial."""
    return platform.strip().lower() == "android" and bool(_NETWORK_ID_RE.search(device_id.strip()))


def canonical_device_id(platform: str, device_id: str) -> str | None:
    """Map USB / LAN / VPN endpoints of one Android phone to its hardware serial.

    USB serials and non-Android IDs are returned directly without invoking ADB. Network endpoints
    resolve ``ro.serialno`` with a 30s cache and return ``None`` when unreachable so mutating
    callers can fail closed instead of splitting locks across endpoints.
    """
    clean = device_id.strip()
    if not clean:
        return None
    if not is_network_device_id(platform, clean):
        return clean
    now = time.monotonic()
    with _IDENTITY_LOCK:
        cached = _IDENTITY_CACHE.get(clean)
        if cached is not None and now - cached[0] < _IDENTITY_TTL_SECONDS:
            return cached[1]
    serial = _query_hardware_serial(clean)
    if serial is not None:
        with _IDENTITY_LOCK:
            _IDENTITY_CACHE[clean] = (time.monotonic(), serial)
    return serial


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch_from_iso(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _get_win32_kernel32() -> Any:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def pid_exists(pid: int) -> bool:
    """Return True if a process with ``pid`` is currently alive on Windows or POSIX."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited = 0x1000
        still_active = 259
        error_access_denied = 5
        kernel32 = _get_win32_kernel32()
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return ctypes.get_last_error() == error_access_denied
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    for attempt in range(3):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except PermissionError:
            if attempt < 2:
                time.sleep(0.02)
                continue
            return None
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.02)
                    continue
                raise
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _epoch_path(platform: str, device_id: str, *, lock_dir: Path | str | None = None) -> Path:
    base_dir = Path(lock_dir) if lock_dir is not None else default_lock_dir()
    return base_dir / f"{safe_device_key(platform, device_id)}.epoch.json"


def _bump_epoch_unlocked(epoch_path: Path, reason: str = "") -> int:
    existing = _read_json_file(epoch_path)
    next_epoch = (int(existing.get("epoch", 0)) if existing else 0) + 1
    _write_json_atomic(
        epoch_path,
        {
            "epoch": next_epoch,
            "reason": reason,
            "updated_at": _iso_from_epoch(time.time()),
            "pid": os.getpid(),
        },
    )
    return next_epoch


def read_device_epoch(platform: str, device_id: str, *, lock_dir: Path | str | None = None) -> int:
    """Read current snapshot invalidation epoch for a device (0 if never bumped)."""
    data = _read_json_file(_epoch_path(platform, device_id, lock_dir=lock_dir))
    if not data:
        return 0
    try:
        return int(data.get("epoch", 0))
    except (TypeError, ValueError):
        return 0


def bump_device_epoch(
    platform: str,
    device_id: str,
    *,
    reason: str = "",
    lock_dir: Path | str | None = None,
) -> int:
    """Atomically increment per-device invalidation epoch under the device FileLock."""
    base_dir = Path(lock_dir) if lock_dir is not None else default_lock_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    key = safe_device_key(platform, device_id)
    with FileLock(str(base_dir / f"{key}.lock"), timeout=2.0):
        return _bump_epoch_unlocked(base_dir / f"{key}.epoch.json", reason=reason)


class DeviceLease:
    """Cross-process exclusive device lease with heartbeat and manual-takeover protection."""

    def __init__(
        self,
        platform: str,
        device_id: str,
        *,
        owner: str = "agent-mobile",
        task: str = "automation",
        lock_dir: Path | str | None = None,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        stale_seconds: float = DEFAULT_STALE_SECONDS,
        pid_checker: Callable[[int], bool] = pid_exists,
        clock: Callable[[], float] = time.time,
        aliases: Iterable[str] = (),
        canonicalize: bool = False,
    ) -> None:
        self.platform = platform.strip().lower()
        self.device_id = device_id.strip()
        self.owner = owner.strip() or "agent-mobile"
        self.task = task.strip() or "automation"
        self.lock_dir = Path(lock_dir) if lock_dir is not None else default_lock_dir()
        self.heartbeat_interval = float(heartbeat_interval)
        self.stale_seconds = float(stale_seconds)
        self._pid_checker = pid_checker
        self._clock = clock

        lock_id = self.device_id
        if canonicalize and is_network_device_id(self.platform, self.device_id):
            resolved = canonical_device_id(self.platform, self.device_id)
            if resolved is None:
                raise LeaseError(
                    f"Cannot verify hardware serial for network device {self.platform}:{self.device_id}"
                )
            lock_id = resolved
        self.lock_identity = lock_id
        key = safe_device_key(self.platform, lock_id)
        self.lock_path = self.lock_dir / f"{key}.lock"
        self.lease_path = self.lock_dir / f"{key}.lease.json"
        self._filelock = FileLock(str(self.lock_path))
        legacy_keys = sorted(
            {
                safe_device_key(self.platform, alias.strip())
                for alias in (self.device_id, *aliases)
                if alias and alias.strip()
            }
            - {key}
        )
        self._legacy: list[tuple[FileLock, Path]] = [
            (FileLock(str(self.lock_dir / f"{k}.lock")), self.lock_dir / f"{k}.lease.json")
            for k in legacy_keys
        ]
        self._held = False
        self._stop_hb = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._meta: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        """Inspect current lease metadata without taking ownership."""
        meta = _read_json_file(self.lease_path)
        epoch = read_device_epoch(self.platform, self.device_id, lock_dir=self.lock_dir)
        if not meta:
            return {
                "active": False,
                "mode": None,
                "epoch": epoch,
                "stale_reclaimable": False,
                "lease": None,
            }
        now = self._clock()
        hb_epoch = float(meta.get("heartbeat_epoch") or _epoch_from_iso(meta.get("heartbeat_at")))
        age = max(0.0, round(now - hb_epoch, 2))
        alive = self._pid_checker(int(meta.get("pid") or 0))
        reclaimable = meta.get("mode") != "manual" and (not alive) and age > self.stale_seconds
        return {
            "active": True,
            "mode": meta.get("mode", "auto"),
            "epoch": epoch,
            "pid_alive": alive,
            "heartbeat_age_s": age,
            "stale_reclaimable": reclaimable,
            "lease": meta,
        }

    def acquire(self, timeout: float = 0.5, *, reclaim_owner: str | None = None) -> dict[str, Any]:
        """Acquire exclusive device ownership unless held or locked in manual takeover mode.

        When ``reclaim_owner`` is specified and matches the dead owner of an ``auto`` lease,
        the stale grace window can be bypassed safely (still rejected if PID is alive or mode is manual).
        """
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._filelock.acquire(timeout=timeout)
        except Timeout as exc:
            meta = _read_json_file(self.lease_path)
            if meta and meta.get("mode") == "manual":
                raise ManualTakeoverError(
                    f"Device {self.platform}:{self.device_id} is locked in manual takeover mode "
                    f"(owner={meta.get('owner')})"
                ) from exc
            raise LeaseError(
                f"Device {self.platform}:{self.device_id} is currently leased ({meta})"
            ) from exc

        try:
            self._acquire_legacy(timeout)
            existing = _read_json_file(self.lease_path)
            now = self._clock()
            if existing is not None:
                mode = existing.get("mode", "auto")
                owner = existing.get("owner")
                pid = int(existing.get("pid") or 0)
                hb_epoch = float(
                    existing.get("heartbeat_epoch") or _epoch_from_iso(existing.get("heartbeat_at"))
                )
                age = now - hb_epoch
                if mode == "manual":
                    raise ManualTakeoverError(
                        f"Device {self.platform}:{self.device_id} is locked in manual takeover mode "
                        f"(owner={owner}, task={existing.get('task')})"
                    )
                if self._pid_checker(pid):
                    raise LeaseError(
                        f"Device {self.platform}:{self.device_id} already leased by live pid={pid} (owner={owner})"
                    )
                if age <= self.stale_seconds and not (reclaim_owner and owner == reclaim_owner):
                    raise LeaseError(
                        f"Device {self.platform}:{self.device_id} lease from dead pid={pid} still in grace window "
                        f"({age:.1f}s <= {self.stale_seconds:.1f}s)"
                    )

            meta = {
                "platform": self.platform,
                "device_id": self.device_id,
                "owner": self.owner,
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "task": self.task,
                "started_at": _iso_from_epoch(now),
                "heartbeat_at": _iso_from_epoch(now),
                "heartbeat_epoch": now,
                "mode": "auto",
            }
            _write_json_atomic(self.lease_path, meta)
            self._meta = meta
            self._held = True
            self._start_heartbeat()
            return dict(meta)
        except Exception:
            self._release_legacy()
            if self._filelock.is_locked:
                self._filelock.release()
            raise

    def _acquire_legacy(self, timeout: float) -> None:
        for lock, lease_path in self._legacy:
            try:
                lock.acquire(timeout=timeout)
            except Timeout as exc:
                raise LeaseError(
                    f"Device {self.platform} lock busy under an address-based alias key"
                ) from exc
            meta = _read_json_file(lease_path)
            if not meta:
                continue
            if meta.get("mode") == "manual":
                raise ManualTakeoverError(
                    f"Device {self.platform} is in manual takeover mode under an address-based alias key"
                )
            hb_epoch = float(meta.get("heartbeat_epoch") or _epoch_from_iso(meta.get("heartbeat_at")))
            if (
                self._pid_checker(int(meta.get("pid") or 0))
                or self._clock() - hb_epoch <= self.stale_seconds
            ):
                raise LeaseError(
                    f"Device {self.platform} already leased under an address-based alias key"
                )

    def _release_legacy(self) -> None:
        for lock, _ in self._legacy:
            if lock.is_locked:
                lock.release()

    def invalidate_snapshots(self, reason: str) -> None:
        """Advance the device epoch while this lease owns the device lock."""
        with self._state_lock:
            if not self._held:
                raise LeaseError("A held device lease is required to invalidate snapshots")
            path = _epoch_path(self.platform, self.device_id, lock_dir=self.lock_dir)
            _bump_epoch_unlocked(path, reason=reason)

    def heartbeat(self) -> dict[str, Any] | None:
        with self._state_lock:
            if not self._held or self._meta is None or self._stop_hb.is_set():
                return None
            now = self._clock()
            self._meta["heartbeat_at"] = _iso_from_epoch(now)
            self._meta["heartbeat_epoch"] = now
            _write_json_atomic(self.lease_path, self._meta)
            return dict(self._meta)

    def _start_heartbeat(self) -> None:
        if self.heartbeat_interval <= 0:
            return
        self._stop_hb.clear()

        def _loop() -> None:
            while not self._stop_hb.wait(self.heartbeat_interval):
                try:
                    self.heartbeat()
                except OSError:
                    pass

        self._hb_thread = threading.Thread(
            target=_loop,
            name=f"ama-lease-hb-{self.platform}",
            daemon=True,
        )
        self._hb_thread.start()

    def release(self) -> None:
        self._stop_hb.set()
        if self._hb_thread is not None:
            self._hb_thread.join(timeout=2.0)
            self._hb_thread = None

        with self._state_lock:
            if self._held:
                cur = _read_json_file(self.lease_path)
                if cur and int(cur.get("pid") or 0) == os.getpid() and cur.get("mode") != "manual":
                    try:
                        self.lease_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._held = False
                self._meta = None

        self._release_legacy()
        if self._filelock.is_locked:
            self._filelock.release()

    def __enter__(self) -> DeviceLease:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def ensure_write_allowed(
    platform: str,
    device_id: str,
    *,
    owner: str = "agent-mobile",
    task: str = "cli-action",
    lock_dir: Path | str | None = None,
) -> DeviceLease:
    lease = DeviceLease(platform, device_id, owner=owner, task=task, lock_dir=lock_dir)
    lease.acquire(timeout=0.5)
    return lease


def set_manual_mode(
    platform: str,
    device_id: str,
    *,
    owner: str = "human",
    task: str = "manual-takeover",
    lock_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Place a device into persistent manual takeover mode and invalidate prior snapshots."""
    base_dir = Path(lock_dir) if lock_dir is not None else default_lock_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    key = safe_device_key(platform, device_id)
    lock_path = base_dir / f"{key}.lock"
    lease_path = base_dir / f"{key}.lease.json"
    epoch_path = base_dir / f"{key}.epoch.json"
    try:
        with FileLock(str(lock_path), timeout=2.0):
            now = time.time()
            meta = {
                "platform": platform.strip().lower(),
                "device_id": device_id.strip(),
                "owner": owner.strip() or "human",
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "task": task.strip() or "manual-takeover",
                "started_at": _iso_from_epoch(now),
                "heartbeat_at": _iso_from_epoch(now),
                "heartbeat_epoch": now,
                "mode": "manual",
            }
            _write_json_atomic(lease_path, meta)
            epoch = _bump_epoch_unlocked(epoch_path, reason="manual_takeover")
            meta["epoch"] = epoch
            return meta
    except Timeout as exc:
        existing = _read_json_file(lease_path)
        raise LeaseError(
            f"Cannot enter manual takeover for {platform}:{device_id}; lock busy ({existing})"
        ) from exc


def clear_manual_mode(
    platform: str,
    device_id: str,
    *,
    lock_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Release manual takeover (or stale lease metadata) and bump invalidation epoch."""
    base_dir = Path(lock_dir) if lock_dir is not None else default_lock_dir()
    key = safe_device_key(platform, device_id)
    lock_path = base_dir / f"{key}.lock"
    lease_path = base_dir / f"{key}.lease.json"
    epoch_path = base_dir / f"{key}.epoch.json"
    if not base_dir.exists():
        return {"released": False, "epoch": 0}
    try:
        with FileLock(str(lock_path), timeout=2.0):
            existed = lease_path.exists()
            lease_path.unlink(missing_ok=True)
            epoch = _bump_epoch_unlocked(epoch_path, reason="manual_release")
            return {"released": existed, "epoch": epoch}
    except Timeout as exc:
        existing = _read_json_file(lease_path)
        raise LeaseError(
            f"Cannot clear lease for {platform}:{device_id}; lock busy ({existing})"
        ) from exc


def recover_device(
    platform: str,
    device_id: str,
    *,
    lock_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Isolated per-device recovery under exclusive lease (never calls global ``adb kill-server``)."""
    plat = platform.strip().lower()
    clean_id = device_id.strip()
    if not clean_id:
        raise ValueError("device_id must be non-empty")
    if plat not in ("android", "ios"):
        raise ValueError(f"Unsupported platform: {platform!r}")

    with DeviceLease(plat, clean_id, owner="agent-mobile", task="recover", lock_dir=lock_dir):
        epoch = _bump_epoch_unlocked(
            _epoch_path(plat, clean_id, lock_dir=lock_dir),
            reason="recover",
        )
        if plat == "android":
            try:
                res = subprocess.run(
                    [resolve_adb_exe(), "-s", clean_id, "reconnect"],
                    capture_output=True,
                    text=True,
                    errors="ignore",
                    timeout=15,
                )
                return {
                    "platform": "android",
                    "device_id": clean_id,
                    "epoch": epoch,
                    "ok": res.returncode == 0,
                    "detail": (res.stdout or res.stderr).strip(),
                }
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
                return {
                    "platform": "android",
                    "device_id": clean_id,
                    "epoch": epoch,
                    "ok": False,
                    "detail": str(exc),
                }

        try:
            res = subprocess.run(
                [
                    "pymobiledevice3",
                    "--no-color",
                    "developer",
                    "dvt",
                    "pkill",
                    "--udid",
                    clean_id,
                    "WebDriverAgentRunner-Runner",
                ],
                capture_output=True,
                text=True,
                errors="ignore",
                timeout=20,
            )
            detail = (res.stdout or res.stderr).strip() or (
                "pkill succeeded" if res.returncode == 0 else f"pkill failed (rc={res.returncode})"
            )
            return {
                "platform": "ios",
                "device_id": clean_id,
                "epoch": epoch,
                "ok": res.returncode == 0,
                "detail": detail,
            }
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return {
                "platform": "ios",
                "device_id": clean_id,
                "epoch": epoch,
                "ok": False,
                "detail": str(exc),
            }
