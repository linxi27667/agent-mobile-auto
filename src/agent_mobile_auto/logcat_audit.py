"""Android logcat parser and crash/ANR/OOM/StrictMode auditor."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_mobile_auto.errors import InvalidArgsError
from agent_mobile_auto.paths import resolve_adb_exe

_THREADTIME_RE = re.compile(
    r"^((?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
    r"(?:([A-Za-z0-9_.:-]+)\s+)?(\d+)\s+(\d+)\s+([VDIWEFS])\s+([^:\r\n]+?)\s*:\s?(.*)$"
)
_BRIEF_RE = re.compile(r"^([VDIWEFS])/([^\(\r\n]+?)\(\s*(\d+)\)\s*:\s?(.*)$")
_TAG_RE = re.compile(r"^([VDIWEFS])/([^\(:\r\n]+?)\s*:\s?(.*)$")

_PROCESS_PID_RE = re.compile(r"\bProcess:\s*([A-Za-z0-9_.:-]+)\s*,\s*PID:\s*(\d+)")
_DEBUG_HEADER_RE = re.compile(r"\bpid:\s*(\d+),\s*tid:\s*\d+.*?>>>\s*([A-Za-z0-9_.:-]+)\s*<<<")
_DEBUG_PROC_ONLY_RE = re.compile(r">>>\s*([A-Za-z0-9_.:-]+)\s*<<<")
_FATAL_SIGNAL_PID_RE = re.compile(r"\bFatal signal\b.*?\bpid\s+(\d+)\s+\(([A-Za-z0-9_.:-]+)\)")
_START_PROC_RE = re.compile(r"\bStart proc\s+(\d+):([A-Za-z0-9_.-]+)/")
_ANR_RE = re.compile(r"\bANR in\s+([A-Za-z0-9_.:-]+)")
_FATAL_EXC_RE = re.compile(r"\bFATAL EXCEPTION\b")
_NATIVE_CRASH_RE = re.compile(r"\bFatal signal\b|\bSIGSEGV\b|\bSIGABRT\b")
_OOM_RE = re.compile(r"\bOutOfMemoryError\b")
_STRICTMODE_RE = re.compile(
    r"StrictMode(?:\s+policy)?\s+violation|StrictMode\$[A-Za-z0-9_]*Violation",
    re.IGNORECASE,
)
_STACK_FRAME_PKG_RE = re.compile(r"^\s*at\s+([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)\.[A-Z]")


@dataclass(frozen=True, slots=True)
class LogRecord:
    line_no: int
    fmt: str
    timestamp: str
    pid: str | None
    tid: str | None
    level: str
    tag: str
    message: str
    raw: str


def parse_logcat_line(line: str, line_no: int = 1) -> LogRecord:
    """Parse a single Android logcat line in ``threadtime``, ``brief``, ``tag``, or ``raw`` format."""
    stripped = line.rstrip("\r\n")

    m_tt = _THREADTIME_RE.match(stripped)
    if m_tt:
        ts, _uid, pid, tid, level, tag, msg = m_tt.groups()
        return LogRecord(
            line_no=line_no,
            fmt="threadtime",
            timestamp=ts,
            pid=pid,
            tid=tid,
            level=level,
            tag=tag.strip(),
            message=msg,
            raw=stripped,
        )

    m_br = _BRIEF_RE.match(stripped)
    if m_br:
        level, tag, pid, msg = m_br.groups()
        return LogRecord(
            line_no=line_no,
            fmt="brief",
            timestamp="",
            pid=pid,
            tid=None,
            level=level,
            tag=tag.strip(),
            message=msg,
            raw=stripped,
        )

    m_tag = _TAG_RE.match(stripped)
    if m_tag:
        level, tag, msg = m_tag.groups()
        return LogRecord(
            line_no=line_no,
            fmt="tag",
            timestamp="",
            pid=None,
            tid=None,
            level=level,
            tag=tag.strip(),
            message=msg,
            raw=stripped,
        )

    return LogRecord(
        line_no=line_no,
        fmt="raw",
        timestamp="",
        pid=None,
        tid=None,
        level="",
        tag="",
        message=stripped,
        raw=stripped,
    )


def _base_package(proc_name: str) -> str:
    return proc_name.split(":", 1)[0].strip()


def _extract_pid_packages(records: list[LogRecord]) -> dict[str, str]:
    pid_pkg: dict[str, str] = {}
    for idx, rec in enumerate(records):
        msg = rec.message
        m_proc = _PROCESS_PID_RE.search(msg)
        if m_proc:
            pid_pkg[m_proc.group(2)] = _base_package(m_proc.group(1))
        m_dbg = _DEBUG_HEADER_RE.search(msg)
        if m_dbg:
            pid_pkg[m_dbg.group(1)] = _base_package(m_dbg.group(2))
        m_fs = _FATAL_SIGNAL_PID_RE.search(msg)
        if m_fs and "." in m_fs.group(2):
            pid_pkg[m_fs.group(1)] = _base_package(m_fs.group(2))
        m_sp = _START_PROC_RE.search(msg)
        if m_sp:
            pid_pkg[m_sp.group(1)] = _base_package(m_sp.group(2))
        m_anr = _ANR_RE.search(msg)
        if m_anr:
            anr_pkg = _base_package(m_anr.group(1))
            for nxt in records[idx + 1 : min(len(records), idx + 5)]:
                if rec.pid and nxt.pid and nxt.pid != rec.pid:
                    continue
                m_pid = re.search(r"\bPID:\s*(\d+)\b", nxt.message)
                if m_pid:
                    pid_pkg[m_pid.group(1)] = anr_pkg
                    break
    return pid_pkg


def _is_incident_header(msg: str) -> bool:
    return bool(_FATAL_EXC_RE.search(msg) or _ANR_RE.search(msg) or _FATAL_SIGNAL_PID_RE.search(msg))


def _attribute_package(
    records: list[LogRecord],
    idx: int,
    pid_packages: dict[str, str],
) -> tuple[str, list[str]]:
    """Infer the owning Android package and collect nearby block text for filtering."""
    rec = records[idx]
    block_texts: list[str] = [rec.message]
    pkg = ""

    m_anr = _ANR_RE.search(rec.message)
    if m_anr:
        pkg = _base_package(m_anr.group(1))
    if not pkg:
        m_fs = _FATAL_SIGNAL_PID_RE.search(rec.message)
        if m_fs and "." in m_fs.group(2):
            pkg = _base_package(m_fs.group(2))
    if not pkg:
        m_proc = _PROCESS_PID_RE.search(rec.message)
        if m_proc:
            pkg = _base_package(m_proc.group(1))
    if not pkg:
        m_dbg = _DEBUG_PROC_ONLY_RE.search(rec.message)
        if m_dbg:
            pkg = _base_package(m_dbg.group(1))

    is_header = _is_incident_header(rec.message)

    # Inspect forward up to 8 lines in the same block first (crash headers place Process:/stack after header)
    for fwd_idx in range(idx + 1, min(len(records), idx + 9)):
        nxt = records[fwd_idx]
        if rec.pid and nxt.pid and nxt.pid != rec.pid:
            continue
        if rec.pid is None and nxt.pid is not None:
            continue
        if not nxt.raw.strip():
            break
        if _is_incident_header(nxt.message):
            break
        block_texts.append(nxt.message)
        if not pkg:
            m_p = _PROCESS_PID_RE.search(nxt.message)
            if m_p:
                pkg = _base_package(m_p.group(1))
            else:
                m_d = _DEBUG_PROC_ONLY_RE.search(nxt.message)
                if m_d:
                    pkg = _base_package(m_d.group(1))
                else:
                    m_st = _STACK_FRAME_PKG_RE.match(nxt.message)
                    if m_st:
                        cand = m_st.group(1)
                        if not cand.startswith(("java.", "javax.", "android.", "androidx.", "kotlin.", "dalvik.")):
                            pkg = cand

    # For non-header lines (e.g. OOM in stack trace, DEBUG signal after >>> pkg <<<), inspect backward in same block
    if not is_header:
        for back_idx in range(idx - 1, max(-1, idx - 5), -1):
            prev = records[back_idx]
            if rec.pid and prev.pid and prev.pid != rec.pid:
                continue
            if rec.pid is None and prev.pid is not None:
                continue
            if not prev.raw.strip():
                break
            block_texts.append(prev.message)
            if not pkg:
                m_p = _PROCESS_PID_RE.search(prev.message)
                if m_p:
                    pkg = _base_package(m_p.group(1))
                else:
                    m_d = _DEBUG_PROC_ONLY_RE.search(prev.message)
                    if m_d:
                        pkg = _base_package(m_d.group(1))
            if _is_incident_header(prev.message):
                break

    if not pkg and rec.pid and rec.pid in pid_packages:
        pkg = pid_packages[rec.pid]

    return pkg, block_texts


def _matches_package_filter(pkg: str, block_texts: list[str], target_pkg: str) -> bool:
    clean_target = _base_package(target_pkg)
    if pkg:
        if pkg == clean_target or pkg.startswith(f"{clean_target}:"):
            return True
        return False
    pkg_re = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(clean_target)}(?:[:./\s,)]|$)")
    return any(bool(pkg_re.search(line)) for line in block_texts)


def audit_logcat(
    log_text: str,
    *,
    package: str | None = None,
    fail_on_strict_mode: bool = True,
) -> dict[str, Any]:
    """Audit Android logcat text for crashes, ANRs, OOMs, and StrictMode violations."""
    if not isinstance(log_text, str):
        raise InvalidArgsError("log_text must be a string")

    pkg_filter = package.strip() if package and package.strip() else None
    raw_lines = log_text.splitlines()
    records = [parse_logcat_line(line, i) for i, line in enumerate(raw_lines, 1)]
    pid_packages = _extract_pid_packages(records)

    counts = {
        "fatal": 0,
        "anr": 0,
        "native_crash": 0,
        "oom": 0,
        "strict_mode": 0,
    }
    incidents: list[dict[str, Any]] = []

    for idx, rec in enumerate(records):
        msg = rec.message
        matched_categories: list[tuple[str, str]] = []

        if _FATAL_EXC_RE.search(msg):
            matched_categories.append(("fatal", "critical"))
        if _ANR_RE.search(msg):
            matched_categories.append(("anr", "critical"))
        if _NATIVE_CRASH_RE.search(msg):
            matched_categories.append(("native_crash", "critical"))
        if _OOM_RE.search(msg):
            matched_categories.append(("oom", "critical"))
        if _STRICTMODE_RE.search(msg) or (
            rec.tag.strip().lower() == "strictmode"
            and bool(re.search(r"\b(violation|policy)\b", msg, re.IGNORECASE))
        ):
            matched_categories.append(("strict_mode", "warning"))

        if not matched_categories:
            continue

        inferred_pkg, block_texts = _attribute_package(records, idx, pid_packages)
        if pkg_filter and not _matches_package_filter(inferred_pkg, block_texts, pkg_filter):
            continue

        for category, severity in matched_categories:
            counts[category] += 1
            incidents.append(
                {
                    "category": category,
                    "severity": severity,
                    "line_number": rec.line_no,
                    "format": rec.fmt,
                    "timestamp": rec.timestamp,
                    "pid": rec.pid,
                    "tid": rec.tid,
                    "level": rec.level,
                    "tag": rec.tag,
                    "package": inferred_pkg or (pkg_filter or ""),
                    "message": rec.message,
                    "line": rec.raw,
                }
            )

    failing_count = (
        counts["fatal"]
        + counts["anr"]
        + counts["native_crash"]
        + counts["oom"]
        + (counts["strict_mode"] if fail_on_strict_mode else 0)
    )
    return {
        "passed": failing_count == 0,
        "package_filter": pkg_filter,
        "total_lines": len(raw_lines),
        "fatal_count": counts["fatal"],
        "anr_count": counts["anr"],
        "native_crash_count": counts["native_crash"],
        "oom_count": counts["oom"],
        "strict_mode_count": counts["strict_mode"],
        "incident_count": len(incidents),
        "incidents": incidents,
    }


def audit_logcat_file(
    path: str | Path,
    *,
    package: str | None = None,
    fail_on_strict_mode: bool = True,
) -> dict[str, Any]:
    """Read a UTF-8 logcat dump file and audit it."""
    p = Path(path)
    if not p.is_file():
        raise InvalidArgsError(f"Logcat file not found: {p}")
    text = p.read_text(encoding="utf-8", errors="replace")
    return audit_logcat(text, package=package, fail_on_strict_mode=fail_on_strict_mode)


def fetch_android_logcat(
    serial: str,
    *,
    lines: int = 1000,
    clear: bool = False,
    timeout: float = 15.0,
) -> str:
    """Capture recent Android logcat buffer from an explicit ADB serial."""
    clean_serial = serial.strip()
    if not clean_serial:
        raise InvalidArgsError("serial must be non-empty")
    adb = resolve_adb_exe()
    n_lines = max(1, int(lines))
    res = subprocess.run(
        [adb, "-s", clean_serial, "logcat", "-d", "-v", "threadtime", "-t", str(n_lines)],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"adb logcat failed (rc={res.returncode}): {err}")
    if clear:
        subprocess.run(
            [adb, "-s", clean_serial, "logcat", "-c"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    return res.stdout or ""
