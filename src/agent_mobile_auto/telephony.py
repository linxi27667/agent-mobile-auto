"""Android telephony control (dial / hangup / state / dtmf) with explicit serial & DeviceLease."""

from __future__ import annotations

import re
import subprocess
from typing import Any

from agent_mobile_auto.errors import LeaseError, ManualTakeoverError
from agent_mobile_auto.lease import DeviceLease
from agent_mobile_auto.paths import resolve_adb_exe

CALL_STATE_NAMES = {
    0: "IDLE",
    1: "RINGING",
    2: "OFFHOOK",
}

_DTMF_KEYCODES = {
    "0": "KEYCODE_0",
    "1": "KEYCODE_1",
    "2": "KEYCODE_2",
    "3": "KEYCODE_3",
    "4": "KEYCODE_4",
    "5": "KEYCODE_5",
    "6": "KEYCODE_6",
    "7": "KEYCODE_7",
    "8": "KEYCODE_8",
    "9": "KEYCODE_9",
    "*": "KEYCODE_STAR",
    "#": "KEYCODE_POUND",
}

_RE_PHONE_BLOCK = re.compile(r"Phone Id=(\d+)(.*?)(?=\n\s*Phone Id=|\Z)", re.S)
_RE_CALL_STATE = re.compile(r"mCallState\s*=\s*(\d+)")
_RE_VOICE_REG = re.compile(r"mVoiceRegState\s*=\s*(\d+\([^)]*\)|\d+)")
_RE_OPERATOR = re.compile(r"mOperatorAlphaLong\s*=\s*([^\r\n,}]+)")
_VALID_NUMBER_RE = re.compile(r"^\+?[0-9*#]{3,24}$")


def _validate_serial(serial: str) -> str:
    clean_serial = str(serial or "").strip()
    if not clean_serial or any(ch.isspace() for ch in clean_serial):
        raise ValueError("Explicit non-empty --device/--serial without whitespace is required")
    return clean_serial


def parse_telephony_registry(raw: str) -> dict[str, Any]:
    """Parse ``dumpsys telephony.registry`` output into structured per-SIM call states."""
    slots: list[dict[str, Any]] = []
    for match in _RE_PHONE_BLOCK.finditer(raw):
        phone_id = int(match.group(1))
        body = match.group(2)
        m_cs = _RE_CALL_STATE.search(body)
        m_vr = _RE_VOICE_REG.search(body)
        m_op = _RE_OPERATOR.search(body)
        code = int(m_cs.group(1)) if m_cs else 0
        slots.append(
            {
                "phone_id": phone_id,
                "call_state": code,
                "call_state_name": CALL_STATE_NAMES.get(code, f"UNKNOWN_{code}"),
                "voice_reg_state": m_vr.group(1).strip() if m_vr else "",
                "operator": m_op.group(1).strip() if m_op else "",
            }
        )

    active_slot = next((s for s in slots if s["call_state"] != 0), slots[0] if slots else None)
    return {
        "call_state": active_slot["call_state"] if active_slot else 0,
        "call_state_name": active_slot["call_state_name"] if active_slot else "IDLE",
        "operator": ", ".join(s["operator"] for s in slots if s["operator"]),
        "slots": slots,
    }


def _run_adb(serial: str, *adb_args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    clean_serial = _validate_serial(serial)
    adb_exe = resolve_adb_exe()
    return subprocess.run(
        [adb_exe, "-s", clean_serial, *adb_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def get_call_state(serial: str, *, runner: Any = None) -> dict[str, Any]:
    """Read-only query of current telephony state for an explicit Android serial."""
    clean_serial = _validate_serial(serial)
    exec_fn = runner or _run_adb
    proc = exec_fn(clean_serial, "shell", "dumpsys", "telephony.registry")
    if proc.returncode != 0:
        return {"ok": False, "serial": clean_serial, "error": (proc.stderr or proc.stdout).strip()[:300]}
    parsed = parse_telephony_registry(proc.stdout)
    return {"ok": True, "serial": clean_serial, **parsed}


def dial_number(
    serial: str,
    number: str,
    *,
    lock_dir: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """Initiate an outgoing call under DeviceLease using ACTION_CALL."""
    clean_serial = _validate_serial(serial)
    clean_num = re.sub(r"[\s()-]+", "", number.strip())
    if not _VALID_NUMBER_RE.fullmatch(clean_num):
        raise ValueError(f"Invalid phone number format: {number!r}")
    exec_fn = runner or _run_adb
    try:
        with DeviceLease("android", clean_serial, owner="agent-mobile-call", task="call_dial", lock_dir=lock_dir):
            proc = exec_fn(
                clean_serial,
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.CALL",
                "-d",
                f"tel:{clean_num}",
            )
    except (LeaseError, ManualTakeoverError) as exc:
        return {
            "ok": False,
            "state": "BLOCKED",
            "code": str(exc.code),
            "error": "device_lease_unavailable",
        }
    return {
        "ok": proc.returncode == 0,
        "action": "dial",
        "serial": clean_serial,
        "number": clean_num,
        "stdout": proc.stdout.strip()[:200],
        "stderr": proc.stderr.strip()[:200],
    }


def hangup_call(serial: str, *, lock_dir: Any = None, runner: Any = None) -> dict[str, Any]:
    """Hang up active/ringing call via KEYCODE_ENDCALL under DeviceLease."""
    clean_serial = _validate_serial(serial)
    exec_fn = runner or _run_adb
    try:
        with DeviceLease("android", clean_serial, owner="agent-mobile-call", task="call_hangup", lock_dir=lock_dir):
            proc = exec_fn(clean_serial, "shell", "input", "keyevent", "KEYCODE_ENDCALL")
    except (LeaseError, ManualTakeoverError) as exc:
        return {
            "ok": False,
            "state": "BLOCKED",
            "code": str(exc.code),
            "error": "device_lease_unavailable",
        }
    return {
        "ok": proc.returncode == 0,
        "action": "hangup",
        "serial": clean_serial,
        "stderr": proc.stderr.strip()[:200],
    }


def send_dtmf(serial: str, digit: str, *, lock_dir: Any = None, runner: Any = None) -> dict[str, Any]:
    """Send DTMF keyevent under DeviceLease."""
    clean_serial = _validate_serial(serial)
    d = digit.strip()
    keycode = _DTMF_KEYCODES.get(d)
    if not keycode:
        raise ValueError(f"Unsupported DTMF digit: {digit!r}")
    exec_fn = runner or _run_adb
    try:
        with DeviceLease("android", clean_serial, owner="agent-mobile-call", task="call_dtmf", lock_dir=lock_dir):
            proc = exec_fn(clean_serial, "shell", "input", "keyevent", keycode)
    except (LeaseError, ManualTakeoverError) as exc:
        return {
            "ok": False,
            "state": "BLOCKED",
            "code": str(exc.code),
            "error": "device_lease_unavailable",
        }
    return {
        "ok": proc.returncode == 0,
        "action": "dtmf",
        "digit": d,
        "keycode": keycode,
        "serial": clean_serial,
    }
