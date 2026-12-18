"""Trace compiler converting recorded mobile actions into JSON pipelines or Python replay scripts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_mobile_auto.assertions import SUPPORTED_ASSERTIONS
from agent_mobile_auto.errors import InvalidArgsError

SUPPORTED_TRACE_ACTIONS = frozenset(
    {
        "tap",
        "tap_xy",
        "tap_rel",
        "long_press",
        "input",
        "type",
        "type_text",
        "swipe",
        "wait",
        "assert",
        "assert_ui",
        "back",
        "home",
        "observe",
        "launch",
        "launch_app",
        "stop",
        "stop_app",
        "open_url",
        "press_key",
        "sleep",
    }
)


def _extract_raw_steps(trace: Any) -> list[dict[str, Any]]:
    if isinstance(trace, str):
        raw = trace.strip()
        if not raw:
            raise InvalidArgsError("Trace input must not be empty")
        try:
            trace = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Trace JSON is invalid: {exc}") from exc

    if isinstance(trace, dict):
        if isinstance(trace.get("trace"), list):
            steps = trace["trace"]
        elif isinstance(trace.get("steps"), list):
            steps = trace["steps"]
        elif isinstance(trace.get("actions"), list):
            steps = trace["actions"]
        else:
            raise InvalidArgsError("Trace object must contain a 'trace', 'steps', or 'actions' array")
    elif isinstance(trace, list):
        steps = trace
    else:
        raise InvalidArgsError(f"Trace input must be a list or object, got {type(trace).__name__}")

    if not steps:
        raise InvalidArgsError("Trace must contain at least one recorded action")
    for idx, item in enumerate(steps):
        if not isinstance(item, dict):
            raise InvalidArgsError(f"Trace step[{idx}] must be an object")
    return steps


def _normalize_assertions_payload(step: dict[str, Any], idx: int) -> list[dict[str, Any]]:
    detail = step.get("detail") if isinstance(step.get("detail"), dict) else {}
    raw_list = step.get("assertions")
    if raw_list is None and "assertion" in step:
        raw_list = [step["assertion"]] if isinstance(step["assertion"], dict) else step["assertion"]
    if raw_list is None and isinstance(detail.get("assertions"), list):
        raw_list = detail["assertions"]

    if raw_list is None:
        # Support inline assertion dict e.g. {"action": "assert", "type": "text_exists", "text": "OK"}
        # or shorthand {"action": "assert", "text_exists": "OK"}
        kind = step.get("type") or step.get("kind") or step.get("assertion")
        if kind:
            inline = {
                k: v
                for k, v in step.items()
                if k not in {"action", "command", "ok", "ms", "detail", "refresh", "raise_on_fail"}
            }
            raw_list = [inline]
        else:
            shorthand: list[dict[str, Any]] = []
            for key in sorted(SUPPORTED_ASSERTIONS):
                if key in step:
                    val = step[key]
                    if key in {"text_exists", "text_absent"}:
                        shorthand.append({"type": key, "text": val})
                    elif key == "id_exists":
                        shorthand.append({"type": key, "resource_id": val})
                    elif key == "package_equals":
                        shorthand.append({"type": key, "package": val})
                    elif isinstance(val, dict):
                        shorthand.append({"type": key, **val})
            if shorthand:
                raw_list = shorthand

    if not isinstance(raw_list, list) or not raw_list:
        raise InvalidArgsError(f"Trace assert step[{idx}] requires non-empty 'assertions'")

    normalized: list[dict[str, Any]] = []
    for a_idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise InvalidArgsError(f"Trace assert step[{idx}].assertions[{a_idx}] must be an object")
        kind = str(item.get("type") or item.get("kind") or item.get("assertion") or "").strip().lower()
        if kind not in SUPPORTED_ASSERTIONS:
            raise InvalidArgsError(
                f"Unsupported assertion type {kind!r} at trace step[{idx}]; expected one of {sorted(SUPPORTED_ASSERTIONS)}"
            )
        clean_item = dict(item)
        clean_item["type"] = kind
        clean_item.pop("kind", None)
        clean_item.pop("assertion", None)
        normalized.append(clean_item)
    return normalized


def _normalize_tap_step(action: str, step: dict[str, Any], idx: int) -> dict[str, Any]:
    detail = step.get("detail") if isinstance(step.get("detail"), dict) else {}
    from_detail = bool(detail) and not any(
        k in step for k in ("locator", "ref", "target", "rx", "ry", "x", "y")
    )
    merged = {**detail, **step}

    locator = merged.get("locator")
    if locator:
        out: dict[str, Any] = {"action": "tap", "locator": str(locator)}
        if "refresh" in merged:
            out["refresh"] = bool(merged["refresh"])
        return out

    rel = merged.get("rel")
    rx = merged.get("rx")
    ry = merged.get("ry")
    if rx is None and ry is None and isinstance(rel, (list, tuple)) and len(rel) == 2:
        rx, ry = rel[0], rel[1]
    if action == "tap_rel" or (rx is not None and ry is not None):
        if rx is None or ry is None:
            raise InvalidArgsError(f"Trace step[{idx}] {action} requires both rx and ry")
        return {"action": "tap_rel", "rx": float(rx), "ry": float(ry)}

    raw_ref = merged.get("ref") or merged.get("target")
    if raw_ref:
        ref_str = str(raw_ref).strip()
        snap_id = merged.get("snapshot_id")
        if ref_str.startswith("@") or ":" in ref_str:
            scoped = ref_str
        elif from_detail:
            scoped = f"@latest:{ref_str}"
        elif snap_id:
            scoped = f"@{str(snap_id).strip()}:{ref_str}"
        else:
            scoped = f"@latest:{ref_str}"
        return {"action": "tap", "ref": scoped}

    x = merged.get("x")
    y = merged.get("y")
    if x is not None and y is not None:
        snap_id = str(merged.get("snapshot_id") or "latest")
        if from_detail:
            snap_id = "latest"
        return {"action": "tap_xy", "x": int(x), "y": int(y), "snapshot_id": snap_id}

    raise InvalidArgsError(f"Trace step[{idx}] {action} requires locator, ref, (rx, ry), or (x, y)")


def normalize_trace(
    trace: list[dict[str, Any]] | dict[str, Any] | str,
    *,
    skip_failed: bool = False,
) -> list[dict[str, Any]]:
    """Normalize raw or recorded action traces into deterministic ``runner.py``-compatible steps."""
    raw_steps = _extract_raw_steps(trace)
    compiled: list[dict[str, Any]] = []

    for idx, step in enumerate(raw_steps):
        if skip_failed and step.get("ok") is False:
            continue
        action = str(step.get("action") or step.get("command") or "").strip().lower()
        if not action:
            raise InvalidArgsError(f"Trace step[{idx}] missing 'action'")
        if action not in SUPPORTED_TRACE_ACTIONS:
            raise InvalidArgsError(
                f"Unsupported trace action {action!r} at step[{idx}]; supported: {sorted(SUPPORTED_TRACE_ACTIONS)}"
            )

        detail = step.get("detail") if isinstance(step.get("detail"), dict) else {}

        if action in {"tap", "tap_rel", "tap_xy"}:
            compiled.append(_normalize_tap_step(action, step, idx))
            continue

        if action == "long_press":
            tap_norm = _normalize_tap_step("tap", step, idx)
            lp_step: dict[str, Any] = {
                "action": "long_press",
                "duration_ms": int(step.get("duration_ms", detail.get("duration_ms", 800))),
            }
            if "ref" in tap_norm:
                lp_step["ref"] = tap_norm["ref"]
            elif "locator" in tap_norm:
                lp_step["locator"] = tap_norm["locator"]
            else:
                raise InvalidArgsError(f"Trace step[{idx}] long_press requires ref or locator")
            compiled.append(lp_step)
            continue

        if action in {"input", "type", "type_text"}:
            if any(k in step for k in ("locator", "ref", "target", "rx", "ry")):
                compiled.append(_normalize_tap_step("tap", step, idx))
            text_val = step.get("text")
            if text_val is None:
                text_val = step.get("value", detail.get("text"))
            if text_val is None:
                raise InvalidArgsError(f"Trace step[{idx}] {action} requires 'text'")
            compiled.append(
                {
                    "action": "type",
                    "text": str(text_val),
                    "clear": bool(step.get("clear", detail.get("clear", False))),
                }
            )
            continue

        if action == "swipe":
            direction = step.get("direction") or detail.get("direction")
            if not direction or str(direction).strip().lower() not in {"up", "down", "left", "right"}:
                raise InvalidArgsError(f"Trace step[{idx}] swipe requires direction up/down/left/right")
            compiled.append(
                {
                    "action": "swipe",
                    "direction": str(direction).strip().lower(),
                    "distance": float(step.get("distance", detail.get("distance", 0.5))),
                    "duration_ms": int(step.get("duration_ms", detail.get("duration_ms", 300))),
                }
            )
            continue

        if action == "wait":
            wait_step: dict[str, Any] = {"action": "wait"}
            for key in ("text", "role", "resource_id", "app"):
                val = step.get(key)
                if val is not None and str(val) != "":
                    wait_step[key] = str(val)
            if "exact" in step:
                wait_step["exact"] = bool(step["exact"])
            if "gone" in step:
                wait_step["gone"] = bool(step["gone"])
            if not any(k in wait_step for k in ("text", "role", "resource_id", "app")):
                raise InvalidArgsError(
                    f"Trace step[{idx}] wait requires at least one of text, role, resource_id, or app"
                )
            timeout_val = step.get("timeout_s", step.get("timeout", 10.0))
            wait_step["timeout_s"] = float(timeout_val)
            if "interval_s" in step or "interval" in step:
                wait_step["interval_s"] = float(step.get("interval_s", step.get("interval", 0.4)))
            compiled.append(wait_step)
            continue

        if action in {"assert", "assert_ui"}:
            assertions = _normalize_assertions_payload(step, idx)
            compiled.append(
                {
                    "action": "assert",
                    "assertions": assertions,
                    "refresh": bool(step.get("refresh", True)),
                }
            )
            continue

        if action in {"back", "home"}:
            compiled.append({"action": action})
            continue

        if action == "observe":
            obs_step: dict[str, Any] = {
                "action": "observe",
                "mode": str(step.get("mode", "compact")),
            }
            if step.get("interactive_only"):
                obs_step["interactive_only"] = True
            compiled.append(obs_step)
            continue

        if action in {"launch", "launch_app", "stop", "stop_app"}:
            norm_act = "launch" if action.startswith("launch") else "stop"
            app_id = step.get("app") or step.get("app_id") or detail.get("app_id")
            if not app_id:
                raise InvalidArgsError(f"Trace step[{idx}] {action} requires 'app'")
            compiled.append({"action": norm_act, "app": str(app_id)})
            continue

        if action == "open_url":
            url = step.get("url") or detail.get("url")
            if not url:
                raise InvalidArgsError(f"Trace step[{idx}] open_url requires 'url'")
            url_step: dict[str, Any] = {"action": "open_url", "url": str(url)}
            app_id = step.get("app") or step.get("app_id") or detail.get("app_id")
            if app_id:
                url_step["app"] = str(app_id)
            compiled.append(url_step)
            continue

        if action == "press_key":
            key = step.get("key") or detail.get("key")
            if not key:
                raise InvalidArgsError(f"Trace step[{idx}] press_key requires 'key'")
            compiled.append({"action": "press_key", "key": str(key)})
            continue

        if action == "sleep":
            if "ms" in step and "seconds" not in step:
                ms = max(0, int(step["ms"]))
            else:
                ms = max(0, int(round(float(step.get("seconds", 0.3)) * 1000.0)))
            compiled.append({"action": "sleep", "ms": ms})
            continue

    if not compiled:
        raise InvalidArgsError("No runnable steps produced from trace")
    return compiled


def compile_trace_to_pipeline(
    trace: list[dict[str, Any]] | dict[str, Any] | str,
    *,
    name: str = "recorded_workflow",
    stop_on_error: bool = True,
    skip_failed: bool = False,
) -> dict[str, Any]:
    """Compile a recorded mobile action trace into a reusable ``runner.py`` / ``batch`` JSON pipeline."""
    steps = normalize_trace(trace, skip_failed=skip_failed)
    assertion_count = sum(1 for s in steps if s["action"] == "assert")
    return {
        "schema": "agent-mobile-workflow/1.0",
        "name": name,
        "stop_on_error": bool(stop_on_error),
        "step_count": len(steps),
        "assertion_count": assertion_count,
        "steps": steps,
    }


def _step_to_python_lines(step: dict[str, Any], checkpoint_idx: int) -> tuple[list[str], int]:
    action = step["action"]
    if action == "observe":
        args = [f"mode={step.get('mode', 'compact')!r}"]
        if step.get("interactive_only"):
            args.append("interactive_only=True")
        return [f"    mobile.observe({', '.join(args)})"], checkpoint_idx

    if action == "tap":
        if "locator" in step:
            extra = f", refresh={bool(step['refresh'])!r}" if "refresh" in step else ""
            return [f"    mobile.tap({step['locator']!r}{extra})"], checkpoint_idx
        return [f"    mobile.tap({step['ref']!r})"], checkpoint_idx

    if action == "tap_rel":
        return [f"    mobile.tap_rel({step['rx']!r}, {step['ry']!r})"], checkpoint_idx

    if action == "tap_xy":
        sid = step.get("snapshot_id")
        if sid and sid != "latest":
            return [f"    mobile.tap_xy({step['x']!r}, {step['y']!r}, snapshot_id={sid!r})"], checkpoint_idx
        return [f"    mobile.tap_xy({step['x']!r}, {step['y']!r})"], checkpoint_idx

    if action == "long_press":
        target = step.get("locator") or step["ref"]
        return [f"    mobile.long_press({target!r}, duration_ms={step['duration_ms']!r})"], checkpoint_idx

    if action == "type":
        return [f"    mobile.type({step['text']!r}, clear={step['clear']!r})"], checkpoint_idx

    if action == "swipe":
        return [
            f"    mobile.swipe({step['direction']!r}, distance={step['distance']!r}, duration_ms={step['duration_ms']!r})"
        ], checkpoint_idx

    if action == "wait":
        kw: list[str] = []
        for k in ("text", "exact", "role", "resource_id", "app", "gone", "timeout_s", "interval_s"):
            if k in step:
                kw.append(f"{k}={step[k]!r}")
        return [f"    mobile.wait({', '.join(kw)})"], checkpoint_idx

    if action == "assert":
        next_idx = checkpoint_idx + 1
        var = f"_checkpoint_{next_idx}"
        assertions_repr = repr(step["assertions"])
        refresh = bool(step.get("refresh", True))
        return [
            f"    {var} = mobile.assert_ui({assertions_repr}, refresh={refresh!r}, raise_on_fail=True)",
            f"    checkpoints.append({var})",
        ], next_idx

    if action == "back":
        return ["    mobile.back()"], checkpoint_idx

    if action == "home":
        return ["    mobile.home()"], checkpoint_idx

    if action == "launch":
        return [f"    mobile.launch({step['app']!r})"], checkpoint_idx

    if action == "stop":
        return [f"    mobile.stop({step['app']!r})"], checkpoint_idx

    if action == "open_url":
        if "app" in step:
            return [f"    mobile.open_url({step['url']!r}, app_id={step['app']!r})"], checkpoint_idx
        return [f"    mobile.open_url({step['url']!r})"], checkpoint_idx

    if action == "press_key":
        return [f"    mobile.press_key({step['key']!r})"], checkpoint_idx

    if action == "sleep":
        sec = round(int(step.get("ms", 300)) / 1000.0, 3)
        return [f"    mobile.sleep({sec!r})"], checkpoint_idx

    raise InvalidArgsError(f"Cannot emit Python code for action {action!r}")


def compile_trace_to_python(
    trace: list[dict[str, Any]] | dict[str, Any] | str,
    *,
    name: str = "recorded_workflow",
    skip_failed: bool = False,
) -> str:
    """Compile a recorded mobile action trace into a deterministic ``runner.py`` replay script."""
    steps = normalize_trace(trace, skip_failed=skip_failed)
    lines: list[str] = [
        f'"""Deterministic mobile replay workflow: {name}."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        f"WORKFLOW_NAME = {name!r}",
        "",
        "",
        "def run_workflow(mobile: Any) -> dict[str, Any]:",
        '    """Replay recorded actions and verify embedded UI assertion checkpoints."""',
        "    checkpoints: list[dict[str, Any]] = []",
    ]

    chk_idx = 0
    for step in steps:
        emitted, chk_idx = _step_to_python_lines(step, chk_idx)
        lines.extend(emitted)

    lines.extend(
        [
            "    return {",
            '        "ok": True,',
            '        "workflow": WORKFLOW_NAME,',
            f'        "step_count": {len(steps)},',
            '        "checkpoint_count": len(checkpoints),',
            '        "checkpoints": checkpoints,',
            "    }",
            "",
            "",
            'if "mobile" in globals():',
            "    result = run_workflow(mobile)",
            "",
        ]
    )
    return "\n".join(lines)


def export_workflow(
    trace: list[dict[str, Any]] | dict[str, Any] | str,
    *,
    output_format: str = "json",
    name: str = "recorded_workflow",
    stop_on_error: bool = True,
    skip_failed: bool = False,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Export a recorded trace to JSON pipeline or deterministic Python replay script."""
    fmt = output_format.strip().lower()
    if fmt == "py":
        fmt = "python"
    if fmt not in {"json", "python"}:
        raise InvalidArgsError(f"Unsupported workflow export format {output_format!r}; expected 'json' or 'python'")

    pipeline = compile_trace_to_pipeline(
        trace,
        name=name,
        stop_on_error=stop_on_error,
        skip_failed=skip_failed,
    )
    if fmt == "json":
        content = json.dumps(pipeline, ensure_ascii=False, indent=2) + "\n"
    else:
        content = compile_trace_to_python(trace, name=name, skip_failed=skip_failed)

    saved_path: str | None = None
    if out_path is not None:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        saved_path = str(p)

    res: dict[str, Any] = {
        "format": fmt,
        "name": name,
        "step_count": pipeline["step_count"],
        "assertion_count": pipeline["assertion_count"],
        "path": saved_path,
        "content": content,
    }
    if fmt == "json":
        res["pipeline"] = pipeline
    return res
