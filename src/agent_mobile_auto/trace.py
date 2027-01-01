"""Zero-CDN HTML visual trace & PhaseJournal timeline report compiler (v0.7.0).

Turns ``PhaseJournal`` JSONL logs, structured action trace JSONL / JSON arrays,
and optional screenshots into a self-contained single-file HTML audit report with:
- Phase & step latency waterfall bars
- Deterministic UI diff & perceptual frame-hash highlights
- Machine-readable error codes, crash/ANR incidents, and human preemption markers
- Clickable inline screenshot preview with modal zoom (100% offline, zero external CDNs)
- Automatic secret/token/password scrubbing before rendering
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_mobile_auto.errors import InvalidArgsError
from agent_mobile_auto.guards import JOURNAL_EVENTS
from agent_mobile_auto.som import compress_screenshot

TRACE_REPORT_SCHEMA_VERSION = "agent-mobile-auto.trace/v1"

PREEMPTION_CODES = frozenset(
    {
        "USER_TOUCH_ABORT",
        "IN_CALL",
        "FOREGROUND_CHANGED",
        "USER_BUSY_TIMEOUT",
        "MANUAL_TAKEOVER",
        "RISK_SIGNAL",
        "SEND_WINDOW_EXPIRED",
        "ATTEMPT_REUSED",
        "USER_PREEMPTED",
    }
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_-])(cookie|cookies|token|access_token|refresh_token|auth|authorization|"
    r"password|passwd|pwd|secret|api_key|apikey|private_key|session_id|credential|bearer)$",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(
    r"([?&])(token|access_token|api_key|apikey|password|passwd|secret|auth|session|cookie)=([^&#\s]+)",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


def _scrub_str(text: str, *, max_len: int = 400) -> str:
    s = _BEARER_RE.sub(rf"\1 {_REDACTED}", text)
    s = _QUERY_SECRET_RE.sub(rf"\1\2={_REDACTED}", s)
    if len(s) > max_len:
        return f"{s[:max_len]}…[truncated {len(s) - max_len} chars]"
    return s


def _scrub_value(value: Any, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _scrub_str(value)
    if depth >= 6:
        return "[MaxDepth]"
    if isinstance(value, list):
        return [_scrub_value(v, depth=depth + 1) for v in value[:40]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 50:
                out["_truncated_keys"] = len(value) - 50
                break
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                out[ks] = _REDACTED
            else:
                out[ks] = _scrub_value(v, depth=depth + 1)
        return out
    return _scrub_str(str(value))


def _coerce_ts_seconds(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None
        # Heuristic: > 1e12 implies milliseconds
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        try:
            return float(s)
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return None
    return None


def _encode_screenshot_data_uri(
    path_str: str | None,
    raw_b64: str | None,
    *,
    base_dir: Path | None,
    screenshots_dir: Path | None,
    embed: bool,
    max_width: int | None,
) -> tuple[str | None, str | None]:
    if raw_b64 and isinstance(raw_b64, str) and raw_b64.strip():
        cleaned = raw_b64.strip()
        if cleaned.startswith("data:image/"):
            return path_str, cleaned
        return path_str, f"data:image/png;base64,{cleaned}"
    if not path_str or not embed:
        return path_str, None

    cand = Path(path_str)
    resolved: Path | None = None
    if cand.is_file():
        resolved = cand
    elif screenshots_dir is not None and (screenshots_dir / cand.name).is_file():
        resolved = screenshots_dir / cand.name
    elif base_dir is not None and (base_dir / cand).is_file():
        resolved = base_dir / cand
    if resolved is None:
        return path_str, None

    try:
        raw_bytes = resolved.read_bytes()
        ext = resolved.suffix.lower()
        mime = "image/png"
        if max_width and max_width > 0:
            raw_bytes = compress_screenshot(raw_bytes, max_width=max_width, image_format="PNG")
            mime = "image/png"
        elif ext in {".jpg", ".jpeg"}:
            mime = "image/jpeg"
        elif ext == ".webp":
            mime = "image/webp"
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return str(resolved), f"data:{mime};base64,{b64}"
    except Exception:
        return path_str, None


def _read_raw_records(source: str | Path | list[dict[str, Any]] | dict[str, Any]) -> tuple[list[dict[str, Any]], Path | None, list[dict[str, Any]]]:
    invalid_lines: list[dict[str, Any]] = []
    if isinstance(source, list):
        return [r for r in source if isinstance(r, dict)], None, invalid_lines
    if isinstance(source, dict):
        for key in ("steps", "trace", "events", "actions"):
            if isinstance(source.get(key), list):
                return [r for r in source[key] if isinstance(r, dict)], None, invalid_lines
        return [source], None, invalid_lines

    base_dir: Path | None = None
    if isinstance(source, Path):
        if not source.is_file():
            raise InvalidArgsError(f"Trace file not found: {source}")
        base_dir = source.parent
        raw_text = source.read_text(encoding="utf-8", errors="replace")
    elif isinstance(source, str):
        stripped = source.strip()
        if not stripped:
            raise InvalidArgsError("Trace input must not be empty")
        if "\n" not in stripped and not stripped.startswith(("{", "[")):
            cand = Path(stripped)
            if not cand.is_file():
                raise InvalidArgsError(f"Trace file not found: {cand}")
            base_dir = cand.parent
            raw_text = cand.read_text(encoding="utf-8", errors="replace")
        else:
            raw_text = source
    else:
        raise InvalidArgsError(f"Unsupported trace source type: {type(source).__name__}")

    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        return [], base_dir, invalid_lines

    # Try parsing as a single JSON array or object first
    if cleaned.startswith("[") or (cleaned.startswith("{") and "\n" not in cleaned):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return [r for r in parsed if isinstance(r, dict)], base_dir, invalid_lines
            if isinstance(parsed, dict):
                for key in ("steps", "trace", "events", "actions"):
                    if isinstance(parsed.get(key), list):
                        return [r for r in parsed[key] if isinstance(r, dict)], base_dir, invalid_lines
                return [parsed], base_dir, invalid_lines
        except json.JSONDecodeError:
            pass

    # Parse as JSONL (PhaseJournal or structured action trace)
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(cleaned.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            invalid_lines.append({"line": line_no, "reason": str(exc)})
            continue
        if not isinstance(obj, dict):
            invalid_lines.append({"line": line_no, "reason": "JSONL line must decode to an object"})
            continue
        records.append(obj)
    return records, base_dir, invalid_lines


def _normalize_record(
    rec: dict[str, Any],
    *,
    seq: int,
    source_hint: str | None,
    base_dir: Path | None,
    screenshots_dir: Path | None,
    embed_screenshots: bool,
    max_screenshot_width: int | None,
) -> dict[str, Any]:
    event_name = str(rec.get("event") or "").strip()
    is_journal = (source_hint == "phase_journal") or (
        bool(event_name) and event_name in JOURNAL_EVENTS and "action" not in rec and "command" not in rec
    )
    source_kind = "phase_journal" if is_journal else "action"

    action_label = (
        f"phase:{event_name}"
        if is_journal
        else str(rec.get("action") or rec.get("command") or event_name or "step").strip()
    )
    ts_sec = _coerce_ts_seconds(rec.get("ts") or rec.get("timestamp"))
    ts_iso = (
        datetime.fromtimestamp(ts_sec, tz=UTC).isoformat().replace("+00:00", "Z")
        if ts_sec is not None
        else None
    )

    raw_ms = rec.get("ms")
    if raw_ms is None:
        raw_ms = rec.get("duration_ms")
    duration_ms = round(max(0.0, float(raw_ms)), 2) if isinstance(raw_ms, (int, float)) else 0.0

    result_obj = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    detail_obj = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
    err_obj = rec.get("error") if isinstance(rec.get("error"), dict) else {}

    error_code = str(
        rec.get("error_code")
        or rec.get("code")
        or err_obj.get("code")
        or result_obj.get("error_code")
        or ""
    ).strip()
    error_message = str(
        (rec.get("error") if isinstance(rec.get("error"), str) else "")
        or err_obj.get("message")
        or rec.get("error_message")
        or ""
    ).strip()

    state_val = str(rec.get("state") or result_obj.get("state") or "").upper()
    preempted = bool(rec.get("preempted")) or (error_code.upper() in PREEMPTION_CODES)
    crashed = error_code.upper() == "CRASH_ABORT"
    needs_review = state_val == "NEEDS_REVIEW" or error_code.upper() == "NEEDS_REVIEW"

    if is_journal:
        ok = (not error_code) and (not error_message) and not preempted and not crashed
    else:
        ok_raw = rec.get("ok")
        ok = (not error_code and not error_message and not preempted and not crashed and not needs_review) if ok_raw is None else bool(ok_raw)

    if crashed:
        status = "crash"
    elif preempted:
        status = "preempted"
    elif needs_review:
        status = "needs_review"
    elif not ok:
        status = "error"
    elif is_journal:
        status = "phase"
    else:
        status = "ok"

    # Extract diff & frame_diff highlights if present
    diff_info: dict[str, Any] | None = None
    raw_diff = rec.get("diff") or result_obj.get("diff") or detail_obj.get("diff")
    raw_frame_diff = rec.get("frame_diff") or result_obj.get("frame_diff") or detail_obj.get("frame_diff")
    if isinstance(raw_diff, dict) or isinstance(raw_frame_diff, dict):
        diff_info = {}
        if isinstance(raw_diff, dict):
            diff_info["changed"] = bool(raw_diff.get("changed"))
            diff_info["added_count"] = int(raw_diff.get("added_count", len(raw_diff.get("added", []))))
            diff_info["removed_count"] = int(raw_diff.get("removed_count", len(raw_diff.get("removed", []))))
            diff_info["changed_count"] = int(raw_diff.get("changed_count", len(raw_diff.get("modified", []))))
            if isinstance(raw_diff.get("added"), list):
                diff_info["added"] = _scrub_value(raw_diff["added"][:15])
            if isinstance(raw_diff.get("removed"), list):
                diff_info["removed"] = _scrub_value(raw_diff["removed"][:15])
            if isinstance(raw_diff.get("modified"), list):
                diff_info["modified"] = _scrub_value(raw_diff["modified"][:15])
        if isinstance(raw_frame_diff, dict):
            diff_info["frame_diff"] = _scrub_value(raw_frame_diff)

    raw_shot_path = (
        rec.get("screenshot")
        or rec.get("screenshot_path")
        or detail_obj.get("screenshot_path")
        or result_obj.get("path")
    )
    raw_shot_b64 = rec.get("screenshot_b64") or detail_obj.get("screenshot_b64")
    shot_path_str = str(raw_shot_path) if isinstance(raw_shot_path, (str, Path)) and str(raw_shot_path).strip() else None
    resolved_shot, shot_uri = _encode_screenshot_data_uri(
        shot_path_str,
        str(raw_shot_b64) if isinstance(raw_shot_b64, str) else None,
        base_dir=base_dir,
        screenshots_dir=screenshots_dir,
        embed=embed_screenshots,
        max_width=max_screenshot_width,
    )

    extra_detail = {
        k: v
        for k, v in rec.items()
        if k
        not in {
            "screenshot_b64",
            "diff",
            "frame_diff",
        }
    }

    return {
        "seq": seq,
        "source": source_kind,
        "event": event_name or None,
        "index": rec.get("index"),
        "action": action_label,
        "ts_sec": ts_sec,
        "ts": ts_iso,
        "duration_ms": duration_ms,
        "ok": ok,
        "status": status,
        "preempted": preempted,
        "crashed": crashed,
        "error_code": error_code or None,
        "error_message": _scrub_str(error_message) if error_message else None,
        "diff": diff_info,
        "screenshot_path": resolved_shot,
        "screenshot_data_uri": shot_uri,
        "detail": _scrub_value(extra_detail),
    }


def load_trace_events(
    source: str | Path | list[dict[str, Any]] | dict[str, Any],
    *,
    journal_path: str | Path | None = None,
    screenshots_dir: str | Path | None = None,
    embed_screenshots: bool = True,
    max_screenshot_width: int | None = 720,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load and normalize mobile action traces and/or ``PhaseJournal`` JSONL entries."""
    shots_dir = Path(screenshots_dir) if screenshots_dir is not None else None
    raw_primary, primary_dir, invalid = _read_raw_records(source)

    events: list[dict[str, Any]] = []
    for rec in raw_primary:
        events.append(
            _normalize_record(
                rec,
                seq=len(events) + 1,
                source_hint=None,
                base_dir=primary_dir,
                screenshots_dir=shots_dir,
                embed_screenshots=embed_screenshots,
                max_screenshot_width=max_screenshot_width,
            )
        )

    if journal_path is not None:
        raw_journal, j_dir, j_invalid = _read_raw_records(Path(journal_path))
        invalid.extend(j_invalid)
        for rec in raw_journal:
            events.append(
                _normalize_record(
                    rec,
                    seq=len(events) + 1,
                    source_hint="phase_journal",
                    base_dir=j_dir,
                    screenshots_dir=shots_dir,
                    embed_screenshots=embed_screenshots,
                    max_screenshot_width=max_screenshot_width,
                )
            )

    # Sort chronologically if all events carry timestamps, else keep ingestion order
    if events and all(e["ts_sec"] is not None for e in events):
        events.sort(key=lambda e: (float(e["ts_sec"]), int(e["seq"])))

    # Derive inter-phase latency deltas for PhaseJournal entries when duration_ms == 0
    prev_ts: float | None = None
    for idx, ev in enumerate(events, 1):
        ev["seq"] = idx
        ts = ev.get("ts_sec")
        if ev["source"] == "phase_journal" and ev["duration_ms"] == 0.0 and ts is not None and prev_ts is not None:
            ev["duration_ms"] = round(max(0.0, (ts - prev_ts) * 1000.0), 2)
        if ts is not None:
            prev_ts = ts

    return events, invalid


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil((p / 100.0) * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 2)


def summarize_trace(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute latency, status, error code, preemption, and PhaseJournal safety summaries."""
    durations = sorted(float(e.get("duration_ms") or 0.0) for e in events)
    total_ms = round(sum(durations), 2)
    action_count = sum(1 for e in events if e.get("source") == "action")
    phase_count = sum(1 for e in events if e.get("source") == "phase_journal")
    ok_count = sum(1 for e in events if e.get("status") in {"ok", "phase"})
    error_count = sum(1 for e in events if e.get("status") == "error")
    preempted_count = sum(1 for e in events if e.get("status") == "preempted")
    crash_count = sum(1 for e in events if e.get("status") == "crash")
    needs_review_count = sum(1 for e in events if e.get("status") == "needs_review")
    screenshots_embedded = sum(1 for e in events if e.get("screenshot_data_uri"))
    diff_events = sum(1 for e in events if e.get("diff"))

    error_codes: dict[str, int] = {}
    journal_events: list[str] = []
    for e in events:
        code = e.get("error_code")
        if code:
            error_codes[str(code)] = error_codes.get(str(code), 0) + 1
        if e.get("source") == "phase_journal" and e.get("event"):
            journal_events.append(str(e["event"]))

    if not journal_events:
        journal_phase = "none"
    elif "submit_intent" in journal_events or "submitted" in journal_events:
        journal_phase = "possibly_submitted"
    elif "filled" in journal_events:
        cleared = False
        for je in reversed(journal_events):
            if je == "filled":
                cleared = False
                break
            if je == "cleared":
                cleared = True
                break
        journal_phase = "filled_cleared" if cleared else "filled_not_submitted"
    else:
        journal_phase = "untouched"

    total = len(events)
    return {
        "schema_version": TRACE_REPORT_SCHEMA_VERSION,
        "total": total,
        "action_count": action_count,
        "phase_count": phase_count,
        "ok_count": ok_count,
        "error_count": error_count,
        "preempted_count": preempted_count,
        "crash_count": crash_count,
        "needs_review_count": needs_review_count,
        "success_rate": round((ok_count / total) * 100.0, 1) if total else 100.0,
        "total_ms": total_ms,
        "avg_ms": round(total_ms / total, 2) if total else 0.0,
        "p50_ms": _percentile(durations, 50.0),
        "p95_ms": _percentile(durations, 95.0),
        "max_ms": round(durations[-1], 2) if durations else 0.0,
        "error_codes": error_codes,
        "journal_phase": journal_phase,
        "screenshots_embedded": screenshots_embedded,
        "diff_events": diff_events,
    }


def _safe_json_for_script(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_trace_report_html(
    events: list[dict[str, Any]],
    *,
    title: str = "agent-mobile-auto Visual Trace & PhaseJournal Audit Report",
) -> str:
    """Render a standalone zero-CDN interactive HTML timeline & screenshot audit report."""
    summary = summarize_trace(events)
    generated_at = datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")

    # Compute waterfall offsets
    valid_ts = [float(e["ts_sec"]) for e in events if e.get("ts_sec") is not None]
    origin_ts = min(valid_ts) if valid_ts else None
    running_ms = 0.0
    enriched: list[dict[str, Any]] = []
    for ev in events:
        dur = max(0.0, float(ev.get("duration_ms") or 0.0))
        if origin_ts is not None and ev.get("ts_sec") is not None:
            offset_ms = max(0.0, (float(ev["ts_sec"]) - origin_ts) * 1000.0)
        else:
            offset_ms = running_ms
        running_ms = max(running_ms, offset_ms + dur)
        copy_ev = dict(ev)
        copy_ev["offset_ms"] = round(offset_ms, 2)
        enriched.append(copy_ev)

    span_ms = max(1.0, running_ms, float(summary["total_ms"]))
    payload = {
        "title": title,
        "generated_at": generated_at,
        "span_ms": round(span_ms, 2),
        "summary": summary,
        "events": enriched,
    }

    bad_total = summary["error_count"] + summary["crash_count"]
    warn_total = summary["preempted_count"] + summary["needs_review_count"]
    badge_cls = "ok" if (bad_total == 0 and warn_total == 0) else ("error" if bad_total > 0 else "warn")
    badge_label = (
        "ALL OK"
        if (bad_total == 0 and warn_total == 0)
        else f"{bad_total} ERR/CRASH · {warn_total} PREEMPT/REVIEW"
    )

    esc_title = html.escape(title, quote=True)
    esc_gen = html.escape(generated_at, quote=True)
    esc_schema = html.escape(TRACE_REPORT_SCHEMA_VERSION, quote=True)
    esc_jphase = html.escape(str(summary["journal_phase"]), quote=True)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc_title}</title>
  <style>
    :root {{
      --bg: #0b1120;
      --panel: #111a2f;
      --panel-alt: #182542;
      --border: #26365c;
      --text: #e6edf8;
      --muted: #98accb;
      --accent: #38bdf8;
      --ok: #34d399;
      --err: #fb7185;
      --warn: #fbbf24;
      --violet: #a78bfa;
      --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
      --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: radial-gradient(circle at 12% 0%, #16264a 0%, var(--bg) 52%);
      color: var(--text);
      font-family: var(--sans);
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1260px; margin: 0 auto; padding: 26px 20px 64px; }}
    .header {{
      background: linear-gradient(135deg, rgba(24,37,66,0.96), rgba(13,20,38,0.96));
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 22px 26px;
      margin-bottom: 16px;
    }}
    .header-top {{ display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px; align-items: center; }}
    h1 {{ margin: 0; font-size: clamp(20px, 2.8vw, 27px); letter-spacing: -0.02em; }}
    .meta {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 8px; font-family: var(--mono); font-size: 12px; color: var(--muted); }}
    .pill {{
      display: inline-block; padding: 3px 10px; border-radius: 999px; font-family: var(--mono); font-size: 12px;
      border: 1px solid var(--border); background: rgba(56,189,248,0.12); color: var(--accent);
    }}
    .pill.ok {{ color: var(--ok); border-color: rgba(52,211,153,0.4); background: rgba(52,211,153,0.12); }}
    .pill.error {{ color: var(--err); border-color: rgba(251,113,133,0.4); background: rgba(251,113,133,0.12); }}
    .pill.warn {{ color: var(--warn); border-color: rgba(251,191,36,0.4); background: rgba(251,191,36,0.12); }}
    .pill.phase {{ color: var(--violet); border-color: rgba(167,139,250,0.4); background: rgba(167,139,250,0.12); }}

    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 12px; margin-bottom: 16px; }}
    .kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 13px 15px; }}
    .kpi-l {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }}
    .kpi-v {{ font-family: var(--mono); font-size: 21px; font-weight: 700; margin-top: 4px; }}
    .kpi-v.ok {{ color: var(--ok); }}
    .kpi-v.err {{ color: var(--err); }}
    .kpi-v.warn {{ color: var(--warn); }}

    .toolbar {{
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 12px 14px; margin-bottom: 16px;
    }}
    .search {{
      flex: 1 1 240px; min-width: 200px; background: #080d1a; color: var(--text);
      border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px; font-family: var(--mono); font-size: 13px;
    }}
    .chips {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .chip {{
      cursor: pointer; padding: 5px 10px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--panel-alt); color: var(--muted); font-family: var(--mono); font-size: 12px;
    }}
    .chip.active {{ color: var(--accent); border-color: var(--accent); background: rgba(56,189,248,0.16); }}

    .layout {{ display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(320px, 1fr); gap: 16px; align-items: start; }}
    @media (max-width: 960px) {{ .layout {{ grid-template-columns: 1fr; }} }}

    .panel {{ background: var(--panel); border: 1px solid var(--border); border-radius: 14px; overflow: hidden; }}
    .panel-head {{
      padding: 12px 16px; background: var(--panel-alt); border-bottom: 1px solid var(--border);
      display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600;
    }}
    .timeline {{ max-height: 700px; overflow-y: auto; }}
    .row {{
      display: grid; grid-template-columns: 42px minmax(150px, 1.1fr) minmax(130px, 1fr) 76px;
      gap: 10px; align-items: center; padding: 10px 14px;
      border-bottom: 1px solid rgba(38,54,92,0.65); cursor: pointer;
    }}
    .row:hover {{ background: rgba(56,189,248,0.06); }}
    .row.selected {{ background: rgba(56,189,248,0.14); border-left: 3px solid var(--accent); padding-left: 11px; }}
    .seq {{ font-family: var(--mono); font-size: 12px; color: var(--muted); }}
    .act {{ font-family: var(--mono); font-size: 12.5px; color: var(--text); word-break: break-word; }}
    .sub {{ font-size: 11.5px; color: var(--muted); margin-top: 2px; }}
    .track {{ position: relative; height: 14px; background: #080d1a; border-radius: 6px; border: 1px solid rgba(38,54,92,0.8); overflow: hidden; }}
    .bar {{ position: absolute; top: 1px; bottom: 1px; border-radius: 4px; min-width: 4px; }}
    .bar.ok {{ background: linear-gradient(90deg, #10b981, #34d399); }}
    .bar.phase {{ background: linear-gradient(90deg, #7c3aed, #a78bfa); }}
    .bar.error, .bar.crash {{ background: linear-gradient(90deg, #e11d48, #fb7185); }}
    .bar.preempted, .bar.needs_review {{ background: linear-gradient(90deg, #d97706, #fbbf24); }}
    .lat {{ font-family: var(--mono); font-size: 12px; text-align: right; }}

    .detail {{ padding: 16px; }}
    .kv {{ display: grid; grid-template-columns: 115px 1fr; gap: 6px 10px; font-size: 12.5px; margin-bottom: 12px; }}
    .kv-k {{ color: var(--muted); font-family: var(--mono); }}
    .kv-v {{ color: var(--text); font-family: var(--mono); word-break: break-word; }}
    .banner {{
      padding: 10px 12px; border-radius: 10px; margin-bottom: 12px; font-size: 12.5px; font-family: var(--mono);
      border: 1px solid var(--border);
    }}
    .banner.err {{ background: rgba(251,113,133,0.12); border-color: rgba(251,113,133,0.45); color: #fecdd3; }}
    .banner.warn {{ background: rgba(251,191,36,0.12); border-color: rgba(251,191,36,0.45); color: #fde68a; }}
    .diff-chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 12px; }}
    .shot-box {{ margin: 10px 0 14px; text-align: center; }}
    .shot-box img {{ max-width: 100%; max-height: 360px; border-radius: 10px; border: 1px solid var(--border); cursor: zoom-in; }}
    .section {{ font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin-top: 10px; }}
    pre {{
      margin: 6px 0 12px; padding: 12px; background: #080d1a; border: 1px solid var(--border);
      border-radius: 10px; overflow-x: auto; font-family: var(--mono); font-size: 12px; color: #dbeafe; max-height: 260px;
    }}
    .modal {{
      display: none; position: fixed; inset: 0; background: rgba(5,8,18,0.88);
      align-items: center; justify-content: center; z-index: 999; padding: 24px;
    }}
    .modal.open {{ display: flex; }}
    .modal img {{ max-width: 94vw; max-height: 92vh; border-radius: 12px; border: 1px solid var(--border); cursor: zoom-out; }}
    .empty {{ padding: 28px; text-align: center; color: var(--muted); font-size: 13px; }}
    footer {{ margin-top: 22px; color: var(--muted); font-size: 12px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="header">
      <div class="header-top">
        <h1>{esc_title}</h1>
        <div>
          <span class="pill">Zero-CDN Audit Report</span>
          <span class="pill phase">PhaseJournal: {esc_jphase}</span>
          <span class="pill {badge_cls}">{html.escape(badge_label)}</span>
        </div>
      </div>
      <div class="meta">
        <span>Schema: {esc_schema}</span>
        <span>Generated: {esc_gen}</span>
        <span>Embedded Screenshots: {summary['screenshots_embedded']}</span>
        <span>Diff Events: {summary['diff_events']}</span>
      </div>
    </header>

    <section class="kpis">
      <div class="kpi"><div class="kpi-l">Total Events</div><div class="kpi-v">{summary['total']}</div></div>
      <div class="kpi"><div class="kpi-l">Success Rate</div><div class="kpi-v ok">{summary['success_rate']}%</div></div>
      <div class="kpi"><div class="kpi-l">Errors / Crashes</div><div class="kpi-v {'err' if bad_total else 'ok'}">{summary['error_count']} / {summary['crash_count']}</div></div>
      <div class="kpi"><div class="kpi-l">Preempted / Review</div><div class="kpi-v {'warn' if warn_total else 'ok'}">{summary['preempted_count']} / {summary['needs_review_count']}</div></div>
      <div class="kpi"><div class="kpi-l">Total Latency</div><div class="kpi-v">{summary['total_ms']} ms</div></div>
      <div class="kpi"><div class="kpi-l">P95 Latency</div><div class="kpi-v">{summary['p95_ms']} ms</div></div>
    </section>

    <section class="toolbar">
      <input id="q" class="search" type="search" placeholder="Search action, phase, error code, diff..." />
      <div class="chips" id="status-chips">
        <button class="chip active" data-st="all">all</button>
        <button class="chip" data-st="ok">ok</button>
        <button class="chip" data-st="phase">phase</button>
        <button class="chip" data-st="error">error</button>
        <button class="chip" data-st="crash">crash</button>
        <button class="chip" data-st="preempted">preempted</button>
        <button class="chip" data-st="needs_review">needs_review</button>
      </div>
      <div class="chips" id="src-chips">
        <button class="chip active" data-src="all">all sources</button>
        <button class="chip" data-src="action">actions</button>
        <button class="chip" data-src="phase_journal">phase journal</button>
      </div>
    </section>

    <section class="layout">
      <div class="panel">
        <div class="panel-head">
          <span>Phase &amp; Action Latency Timeline</span>
          <span id="vis-count">{summary['total']} / {summary['total']}</span>
        </div>
        <div id="timeline" class="timeline"></div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <span>Step &amp; Visual Diff Inspector</span>
          <span id="sel-badge" class="pill">—</span>
        </div>
        <div id="detail" class="detail">
          <div class="empty">Select any step or PhaseJournal event to inspect screenshots, diff highlights, error codes, and preemption context.</div>
        </div>
      </div>
    </section>

    <footer>
      <span>agent-mobile-auto · Single-File Offline Visual Trace &amp; PhaseJournal Report</span>
      <span>Span: {round(span_ms)} ms · Auto-scrubbed secrets</span>
    </footer>
  </div>

  <div id="modal" class="modal" title="Click to close"><img id="modal-img" alt="Zoomed screenshot" /></div>
  <script id="mobile-trace-data" type="application/json">{_safe_json_for_script(payload)}</script>
  <script>
    (function () {{
      var data = JSON.parse(document.getElementById('mobile-trace-data').textContent || '{{}}');
      var events = Array.isArray(data.events) ? data.events : [];
      var spanMs = Math.max(1, Number(data.span_ms) || 1);
      var state = {{ st: 'all', src: 'all', q: '', sel: events.length ? events[0].seq : null }};

      var listEl = document.getElementById('timeline');
      var detailEl = document.getElementById('detail');
      var visEl = document.getElementById('vis-count');
      var selBadge = document.getElementById('sel-badge');
      var qEl = document.getElementById('q');
      var modal = document.getElementById('modal');
      var modalImg = document.getElementById('modal-img');
      modal.addEventListener('click', function () {{ modal.classList.remove('open'); }});

      Array.prototype.forEach.call(document.getElementById('status-chips').children, function (b) {{
        b.addEventListener('click', function () {{
          state.st = b.getAttribute('data-st');
          Array.prototype.forEach.call(b.parentNode.children, function (c) {{
            c.classList.toggle('active', c.getAttribute('data-st') === state.st);
          }});
          render();
        }});
      }});
      Array.prototype.forEach.call(document.getElementById('src-chips').children, function (b) {{
        b.addEventListener('click', function () {{
          state.src = b.getAttribute('data-src');
          Array.prototype.forEach.call(b.parentNode.children, function (c) {{
            c.classList.toggle('active', c.getAttribute('data-src') === state.src);
          }});
          render();
        }});
      }});
      qEl.addEventListener('input', function () {{
        state.q = String(qEl.value || '').trim().toLowerCase();
        render();
      }});

      function matches(ev) {{
        if (state.st !== 'all' && ev.status !== state.st) return false;
        if (state.src !== 'all' && ev.source !== state.src) return false;
        if (state.q) {{
          var hay = JSON.stringify([ev.action, ev.event, ev.status, ev.error_code, ev.error_message, ev.detail]).toLowerCase();
          if (hay.indexOf(state.q) === -1) return false;
        }}
        return true;
      }}

      function renderDetail(ev) {{
        detailEl.textContent = '';
        if (!ev) {{
          selBadge.textContent = '—';
          var e = document.createElement('div');
          e.className = 'empty';
          e.textContent = 'No matching events.';
          detailEl.appendChild(e);
          return;
        }}
        selBadge.textContent = '#' + ev.seq + ' · ' + ev.status;

        if (ev.crashed || ev.status === 'error') {{
          var b = document.createElement('div');
          b.className = 'banner err';
          b.textContent = (ev.error_code || 'ERROR') + (ev.error_message ? ': ' + ev.error_message : '');
          detailEl.appendChild(b);
        }} else if (ev.preempted || ev.status === 'needs_review') {{
          var bw = document.createElement('div');
          bw.className = 'banner warn';
          bw.textContent = (ev.preempted ? 'PREEMPTED: ' : 'NEEDS_REVIEW: ') + (ev.error_code || ev.status) + (ev.error_message ? ' — ' + ev.error_message : '');
          detailEl.appendChild(bw);
        }}

        var kv = document.createElement('div');
        kv.className = 'kv';
        var rows = [
          ['Sequence', '#' + ev.seq + ' (' + ev.source + ')'],
          ['Action / Phase', ev.action],
          ['Status', ev.status],
          ['Timestamp', ev.ts || '—'],
          ['Duration', ev.duration_ms + ' ms (offset +' + (ev.offset_ms || 0) + ' ms)'],
          ['Error Code', ev.error_code || '—'],
        ];
        rows.forEach(function (pair) {{
          var k = document.createElement('div'); k.className = 'kv-k'; k.textContent = pair[0];
          var v = document.createElement('div'); v.className = 'kv-v'; v.textContent = pair[1];
          kv.appendChild(k); kv.appendChild(v);
        }});
        detailEl.appendChild(kv);

        if (ev.diff) {{
          var ds = document.createElement('div');
          ds.className = 'section';
          ds.textContent = 'UI & Frame Diff Highlights';
          detailEl.appendChild(ds);
          var dc = document.createElement('div');
          dc.className = 'diff-chips';
          if (typeof ev.diff.added_count === 'number') {{
            var p1 = document.createElement('span'); p1.className = 'pill ok'; p1.textContent = '+' + ev.diff.added_count + ' added'; dc.appendChild(p1);
          }}
          if (typeof ev.diff.removed_count === 'number') {{
            var p2 = document.createElement('span'); p2.className = 'pill error'; p2.textContent = '-' + ev.diff.removed_count + ' removed'; dc.appendChild(p2);
          }}
          if (typeof ev.diff.changed_count === 'number') {{
            var p3 = document.createElement('span'); p3.className = 'pill warn'; p3.textContent = '~' + ev.diff.changed_count + ' modified'; dc.appendChild(p3);
          }}
          if (ev.diff.frame_diff && typeof ev.diff.frame_diff.hamming_distance === 'number') {{
            var p4 = document.createElement('span'); p4.className = 'pill'; p4.textContent = 'dHash Δ=' + ev.diff.frame_diff.hamming_distance; dc.appendChild(p4);
          }}
          detailEl.appendChild(dc);
          var dpre = document.createElement('pre');
          dpre.textContent = JSON.stringify(ev.diff, null, 2);
          detailEl.appendChild(dpre);
        }}

        if (ev.screenshot_data_uri) {{
          var ss = document.createElement('div');
          ss.className = 'section';
          ss.textContent = 'Captured Screenshot (Click to Zoom)';
          detailEl.appendChild(ss);
          var box = document.createElement('div');
          box.className = 'shot-box';
          var img = document.createElement('img');
          img.src = ev.screenshot_data_uri;
          img.alt = 'Step ' + ev.seq + ' screenshot';
          img.addEventListener('click', function () {{
            modalImg.src = ev.screenshot_data_uri;
            modal.classList.add('open');
          }});
          box.appendChild(img);
          detailEl.appendChild(box);
        }}

        var jl = document.createElement('div');
        jl.className = 'section';
        jl.textContent = 'Sanitized Event Payload';
        detailEl.appendChild(jl);
        var pre = document.createElement('pre');
        pre.textContent = JSON.stringify(ev.detail, null, 2);
        detailEl.appendChild(pre);
      }}

      function render() {{
        var vis = events.filter(matches);
        visEl.textContent = vis.length + ' / ' + events.length;
        listEl.textContent = '';
        if (!vis.length) {{
          var e = document.createElement('div');
          e.className = 'empty';
          e.textContent = 'No events match current filter.';
          listEl.appendChild(e);
          renderDetail(null);
          return;
        }}
        var selected = vis.find(function (x) {{ return x.seq === state.sel; }}) || vis[0];
        state.sel = selected.seq;
        vis.forEach(function (ev) {{
          var row = document.createElement('div');
          row.className = 'row' + (ev.seq === state.sel ? ' selected' : '');
          row.addEventListener('click', function () {{ state.sel = ev.seq; render(); }});

          var seq = document.createElement('div'); seq.className = 'seq'; seq.textContent = '#' + ev.seq;
          var mid = document.createElement('div');
          var act = document.createElement('div'); act.className = 'act'; act.textContent = ev.action;
          var sub = document.createElement('div'); sub.className = 'sub';
          var tags = [ev.source];
          if (ev.error_code) tags.push(ev.error_code);
          if (ev.diff) tags.push('diff');
          if (ev.screenshot_data_uri) tags.push('img');
          sub.textContent = tags.join(' · ');
          mid.appendChild(act); mid.appendChild(sub);

          var tr = document.createElement('div'); tr.className = 'track';
          var br = document.createElement('div'); br.className = 'bar ' + ev.status;
          var leftPct = Math.min(96, Math.max(0, ((ev.offset_ms || 0) / spanMs) * 100));
          var wPct = Math.min(100 - leftPct, Math.max(2, ((Number(ev.duration_ms) || 0) / spanMs) * 100));
          br.style.left = leftPct.toFixed(2) + '%';
          br.style.width = wPct.toFixed(2) + '%';
          tr.appendChild(br);

          var lat = document.createElement('div'); lat.className = 'lat'; lat.textContent = ev.duration_ms + ' ms';
          row.appendChild(seq); row.appendChild(mid); row.appendChild(tr); row.appendChild(lat);
          listEl.appendChild(row);
        }});
        renderDetail(selected);
      }}

      render();
    }})();
  </script>
</body>
</html>
"""


def compile_trace_report(
    source: str | Path | list[dict[str, Any]] | dict[str, Any],
    *,
    journal_path: str | Path | None = None,
    screenshots_dir: str | Path | None = None,
    out_path: str | Path | None = None,
    title: str = "agent-mobile-auto Visual Trace & PhaseJournal Audit Report",
    embed_screenshots: bool = True,
    max_screenshot_width: int | None = 720,
    write_file: bool = True,
    include_html: bool = False,
) -> dict[str, Any]:
    """Compile a trace / ``PhaseJournal`` JSONL (+ screenshots) into a single-file HTML report."""
    events, invalid_lines = load_trace_events(
        source,
        journal_path=journal_path,
        screenshots_dir=screenshots_dir,
        embed_screenshots=embed_screenshots,
        max_screenshot_width=max_screenshot_width,
    )
    html_text = render_trace_report_html(events, title=title)
    summary = summarize_trace(events)

    written_path: str | None = None
    if write_file:
        if out_path is not None:
            dest = Path(out_path)
        elif isinstance(source, (str, Path)) and Path(str(source)).is_file():
            src_p = Path(str(source))
            dest = src_p.with_suffix(".html")
        else:
            raise InvalidArgsError("out_path is required when writing HTML report from non-file input")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html_text, encoding="utf-8")
        written_path = str(dest.resolve())

    result: dict[str, Any] = {
        "out_path": written_path,
        "html_bytes": len(html_text.encode("utf-8")),
        "invalid_lines": invalid_lines,
        "summary": summary,
    }
    if include_html:
        result["html"] = html_text
    return result
