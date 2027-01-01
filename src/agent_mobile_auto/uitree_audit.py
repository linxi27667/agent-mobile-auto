"""Offline Android uiautomator XML hierarchy diffing and automation playbook selector linter.

Provides 100% offline deterministic analysis with zero ADB/device dependency:
- Full Android ``uiautomator`` XML hierarchy parsing (preserving tree paths, depth,
  ``resource-id``, ``content-desc``, ``text``, ``class``, ``package``, and ``bounds``).
- Multi-pass deterministic control tree diffing with explicit drift inventories for
  ``resource-id``, ``content-desc``, and ``bounds`` (highlighting shifts exceeding the
  24px pre-tap freshness invariant).
- Static linting of mobile automation playbooks (batch/recorded JSON pipelines) for:
  1. Pure coordinate taps/swipes (``RAW_COORDINATE_TAP``)
  2. Fragile unanchored index/XPath/unscoped-ref selectors (``FRAGILE_UNANCHORED_INDEX``)
  3. Missing explicit timeouts or post-action fallback/recovery guards
     (``MISSING_TIMEOUT_OR_FALLBACK``)
  4. High-risk submit/payment/transfer/delete nodes missing human confirmation gates
     (``HIGH_RISK_NO_HUMAN_GATE``)
  5. Cross-checked drifted/removed targets when paired with an XML diff
     (``DRIFTED_SELECTOR_TARGET``)
- Unified JSON + standalone zero-CDN offline HTML audit card compilation.
"""

from __future__ import annotations

import html
import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_mobile_auto.errors import InvalidArgsError
from agent_mobile_auto.trace import _scrub_value

UITREE_AUDIT_SCHEMA_VERSION = "agent-mobile-auto.uitree-audit/v1"
PRE_TAP_MAX_SHIFT_PX = 24.0

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FRAGILE_INDEX_RE = re.compile(
    r"(?:>>\s*nth=\d+|\[\d+\]|(?:^|\s|,)(?:index|instance)\s*=\s*\d+|\bxpath\s*=.*\[\d+\])",
    re.IGNORECASE,
)
_BARE_REF_RE = re.compile(r"^@?e\d+$", re.IGNORECASE)
_GENERIC_ROLE_ONLY_RE = re.compile(
    r"^(?:role:)?(?:View|ViewGroup|FrameLayout|LinearLayout|RelativeLayout|ConstraintLayout|android\.view\.View)$",
    re.IGNORECASE,
)
_HIGH_RISK_RE = re.compile(
    r"(?:支付|立即支付|确认支付|付款|立即付款|去结算|结算|提交订单|确认下单|立即下单|"
    r"转账|确认转账|提现|确认提现|删除|永久删除|注销|清空|确认提交|立即提交|发红包|群发|"
    r"授权登录|同意授权|\b(?:pay|pay\s*now|confirm\s*payment|checkout|place\s*order|"
    r"submit\s*order|purchase|transfer|withdraw|send\s*money|delete|remove\s*account|"
    r"wipe|publish\s*all|authorize)\b)",
    re.IGNORECASE,
)
_MUTATING_ACTIONS = frozenset(
    {
        "tap",
        "tap_xy",
        "tap_rel",
        "click",
        "long_press",
        "swipe",
        "swipe_xy",
        "type",
        "type_text",
        "input",
        "open_url",
        "launch",
        "launch_app",
        "stop",
        "stop_app",
        "press_key",
    }
)
_WAIT_ACTIONS = frozenset({"wait", "wait_for", "wait_stable", "wait_until", "sleep"})
_VERIFY_OR_RECOVER_ACTIONS = frozenset(
    {"assert", "assert_ui", "wait", "wait_for", "wait_stable", "wait_until", "observe"}
)
_HUMAN_GATE_KEYS = (
    "require_human_confirm",
    "human_gate",
    "human_confirm",
    "manual_confirm",
    "confirm_gate",
    "approval_required",
    "require_confirm",
)
_FALLBACK_KEYS = (
    "fallback",
    "on_error",
    "on_failure",
    "recover",
    "recovery",
    "retry_policy",
    "assert",
    "assertions",
    "verify",
    "postcondition",
)


def _bool_attr(val: str | None, *, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() == "true"


def _clean_text(val: str | None) -> str:
    if not val:
        return ""
    return " ".join(val.split())


def _short_class(class_name: str) -> str:
    return class_name.rsplit(".", 1)[-1] if class_name else "Node"


@dataclass(slots=True)
class AndroidHierarchyNode:
    """Single node parsed from an Android ``uiautomator`` XML hierarchy dump."""

    node_id: int
    path: str
    depth: int
    index: int
    class_name: str
    short_class: str
    package: str
    text: str
    content_desc: str
    resource_id: str
    bounds: tuple[int, int, int, int]
    clickable: bool
    long_clickable: bool
    checkable: bool
    checked: bool
    enabled: bool
    focusable: bool
    scrollable: bool
    selected: bool
    password: bool
    child_count: int

    @property
    def center(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bounds
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)

    @property
    def width(self) -> int:
        return max(0, self.bounds[2] - self.bounds[0])

    @property
    def height(self) -> int:
        return max(0, self.bounds[3] - self.bounds[1])

    @property
    def interactive(self) -> bool:
        return (
            self.clickable
            or self.long_clickable
            or self.checkable
            or self.short_class in {"Button", "ImageButton", "EditText", "Switch", "CheckBox", "RadioButton", "SeekBar"}
        )

    def to_dict(self) -> dict[str, Any]:
        cx, cy = self.center
        return {
            "node_id": self.node_id,
            "path": self.path,
            "depth": self.depth,
            "index": self.index,
            "class_name": self.class_name,
            "short_class": self.short_class,
            "package": self.package,
            "text": self.text,
            "content_desc": self.content_desc,
            "resource_id": self.resource_id,
            "bounds": list(self.bounds),
            "center": [round(cx, 1), round(cy, 1)],
            "size": [self.width, self.height],
            "interactive": self.interactive,
            "clickable": self.clickable,
            "enabled": self.enabled,
            "checked": self.checked,
            "selected": self.selected,
        }


def _load_xml_text(source: str | Path) -> str:
    if isinstance(source, Path):
        if not source.is_file():
            raise InvalidArgsError(f"Android XML file not found: {source}")
        return source.read_text(encoding="utf-8")
    if isinstance(source, str):
        stripped = source.strip()
        if not stripped:
            raise InvalidArgsError("Android XML input must not be empty")
        if not stripped.startswith("<"):
            cand = Path(stripped)
            if cand.is_file():
                return cand.read_text(encoding="utf-8")
            raise InvalidArgsError(f"Android XML input is neither raw XML nor an existing file: {source!r}")
        return stripped
    raise InvalidArgsError(f"Unsupported XML source type: {type(source).__name__}")


def parse_android_hierarchy_xml(source: str | Path) -> list[AndroidHierarchyNode]:
    """Parse an Android ``uiautomator`` XML dump into a flat list of path-addressed nodes."""
    raw = _ILLEGAL_XML_RE.sub("", _load_xml_text(source))
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise InvalidArgsError(f"Invalid Android uiautomator XML: {exc}") from exc

    nodes: list[AndroidHierarchyNode] = []

    def walk(el: ET.Element, parent_path: str, depth: int, sibling_ord: int) -> None:
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "hierarchy":
            for child_idx, child in enumerate(list(el)):
                walk(child, "/hierarchy", 0, child_idx)
            return
        if tag != "node":
            for child_idx, child in enumerate(list(el)):
                walk(child, parent_path, depth, child_idx)
            return

        attrib = el.attrib
        class_name = attrib.get("class", "").strip()
        short_cls = _short_class(class_name)
        raw_idx = attrib.get("index")
        try:
            idx_num = int(raw_idx) if raw_idx is not None else sibling_ord
        except ValueError:
            idx_num = sibling_ord

        node_path = f"{parent_path}/{short_cls}[{sibling_ord}]"
        m = _BOUNDS_RE.search(attrib.get("bounds", ""))
        bounds = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))) if m else (0, 0, 0, 0)
        child_nodes = [c for c in list(el) if c.tag.rsplit("}", 1)[-1] == "node"]

        nodes.append(
            AndroidHierarchyNode(
                node_id=len(nodes),
                path=node_path,
                depth=depth,
                index=idx_num,
                class_name=class_name,
                short_class=short_cls,
                package=attrib.get("package", "").strip(),
                text=_clean_text(attrib.get("text")),
                content_desc=_clean_text(attrib.get("content-desc")),
                resource_id=attrib.get("resource-id", "").strip(),
                bounds=bounds,
                clickable=_bool_attr(attrib.get("clickable")),
                long_clickable=_bool_attr(attrib.get("long-clickable")),
                checkable=_bool_attr(attrib.get("checkable")),
                checked=_bool_attr(attrib.get("checked")),
                enabled=_bool_attr(attrib.get("enabled"), default=True),
                focusable=_bool_attr(attrib.get("focusable")),
                scrollable=_bool_attr(attrib.get("scrollable")),
                selected=_bool_attr(attrib.get("selected")),
                password=_bool_attr(attrib.get("password")),
                child_count=len(child_nodes),
            )
        )

        # Number siblings per short_class so sibling_ord stays readable & deterministic
        per_class_counter: dict[str, int] = defaultdict(int)
        for child in child_nodes:
            c_cls = _short_class(child.attrib.get("class", "").strip())
            c_ord = per_class_counter[c_cls]
            per_class_counter[c_cls] += 1
            walk(child, node_path, depth + 1, c_ord)

    walk(root, "", 0, 0)
    if not nodes:
        raise InvalidArgsError("Android uiautomator XML contained zero <node> elements")
    return nodes


def _center_distance(a: AndroidHierarchyNode, b: AndroidHierarchyNode) -> float:
    ax, ay = a.center
    bx, by = b.center
    return round(math.hypot(bx - ax, by - ay), 1)


def _drift_level(score: float) -> str:
    if score <= 0:
        return "none"
    if score < 20:
        return "low"
    if score < 45:
        return "moderate"
    if score < 75:
        return "high"
    return "breaking"


def diff_android_uitree(
    before_xml: str | Path,
    after_xml: str | Path,
    *,
    bounds_shift_threshold_px: float = PRE_TAP_MAX_SHIFT_PX,
) -> dict[str, Any]:
    """Diff two Android ``uiautomator`` XML dumps and emit control tree & drift inventories."""
    b_nodes = parse_android_hierarchy_xml(before_xml)
    a_nodes = parse_android_hierarchy_xml(after_xml)

    b_to_a: dict[int, tuple[int, str]] = {}
    a_used: set[int] = set()

    # Pass 1: Exact (resource_id, class_name, path)
    a_p1: dict[tuple[str, str, str], deque[int]] = defaultdict(deque)
    for ai, n in enumerate(a_nodes):
        if n.resource_id:
            a_p1[(n.resource_id, n.class_name, n.path)].append(ai)
    for bi, n in enumerate(b_nodes):
        if not n.resource_id:
            continue
        q = a_p1.get((n.resource_id, n.class_name, n.path))
        if q:
            ai = q.popleft()
            b_to_a[bi] = (ai, "resource_id+path")
            a_used.add(ai)

    # Pass 2: Same non-empty resource_id + class_name (catches path / bounds / text / content-desc drift)
    a_p2: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    for ai, n in enumerate(a_nodes):
        if ai not in a_used and n.resource_id:
            a_p2[(n.resource_id, n.class_name)].append(ai)
    for bi, n in enumerate(b_nodes):
        if bi in b_to_a or not n.resource_id:
            continue
        q = a_p2.get((n.resource_id, n.class_name))
        if q:
            ai = q.popleft()
            b_to_a[bi] = (ai, "resource_id")
            a_used.add(ai)

    # Pass 3: Same (class_name, content_desc) or (class_name, text) (catches resource-id rename!)
    a_by_desc: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    a_by_text: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    for ai, n in enumerate(a_nodes):
        if ai in a_used:
            continue
        if n.content_desc:
            a_by_desc[(n.class_name, n.content_desc)].append(ai)
        if n.text:
            a_by_text[(n.class_name, n.text)].append(ai)

    for bi, n in enumerate(b_nodes):
        if bi in b_to_a:
            continue
        if n.content_desc:
            q = a_by_desc.get((n.class_name, n.content_desc))
            while q and q[0] in a_used:
                q.popleft()
            if q:
                ai = q.popleft()
                b_to_a[bi] = (ai, "class+content_desc")
                a_used.add(ai)
                continue
        if n.text:
            q = a_by_text.get((n.class_name, n.text))
            while q and q[0] in a_used:
                q.popleft()
            if q:
                ai = q.popleft()
                b_to_a[bi] = (ai, "class+text")
                a_used.add(ai)

    # Pass 4: Exact structural (path, class_name) for remaining slots (catches simultaneous text+id+desc rewrite)
    a_by_path: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    for ai, n in enumerate(a_nodes):
        if ai not in a_used:
            a_by_path[(n.path, n.class_name)].append(ai)
    for bi, n in enumerate(b_nodes):
        if bi in b_to_a:
            continue
        q = a_by_path.get((n.path, n.class_name))
        while q and q[0] in a_used:
            q.popleft()
        if q:
            ai = q.popleft()
            # Only pair layout containers or interactive controls at identical path
            if n.interactive or a_nodes[ai].interactive or (not n.text and not a_nodes[ai].text):
                b_to_a[bi] = (ai, "structural_path")
                a_used.add(ai)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    resource_id_drift: list[dict[str, Any]] = []
    content_desc_drift: list[dict[str, Any]] = []
    bounds_drift: list[dict[str, Any]] = []
    text_drifts = 0
    path_drifts = 0
    unchanged_count = 0

    for bi, old in enumerate(b_nodes):
        if bi not in b_to_a:
            removed.append(old.to_dict())
            continue
        ai, matched_by = b_to_a[bi]
        new = a_nodes[ai]

        changes: dict[str, dict[str, Any]] = {}
        if old.resource_id != new.resource_id:
            changes["resource_id"] = {"before": old.resource_id, "after": new.resource_id}
            resource_id_drift.append(
                {
                    "matched_by": matched_by,
                    "class_name": new.class_name,
                    "short_class": new.short_class,
                    "path_before": old.path,
                    "path_after": new.path,
                    "text": new.text or old.text,
                    "content_desc": new.content_desc or old.content_desc,
                    "before_id": old.resource_id,
                    "after_id": new.resource_id,
                    "interactive": old.interactive or new.interactive,
                    "severity": "critical" if (old.interactive or new.interactive) else "medium",
                }
            )
        if old.content_desc != new.content_desc:
            changes["content_desc"] = {"before": old.content_desc, "after": new.content_desc}
            content_desc_drift.append(
                {
                    "matched_by": matched_by,
                    "class_name": new.class_name,
                    "short_class": new.short_class,
                    "path": new.path,
                    "resource_id": new.resource_id or old.resource_id,
                    "text": new.text or old.text,
                    "before_desc": old.content_desc,
                    "after_desc": new.content_desc,
                    "interactive": old.interactive or new.interactive,
                    "severity": "high" if (old.interactive or new.interactive) else "low",
                }
            )
        if old.text != new.text:
            changes["text"] = {"before": old.text, "after": new.text}
            text_drifts += 1
        if old.path != new.path:
            changes["path"] = {"before": old.path, "after": new.path}
            path_drifts += 1
        if old.bounds != new.bounds:
            shift_px = _center_distance(old, new)
            size_delta = [new.width - old.width, new.height - old.height]
            exceeds = shift_px > bounds_shift_threshold_px
            changes["bounds"] = {
                "before": list(old.bounds),
                "after": list(new.bounds),
                "center_shift_px": shift_px,
                "size_delta_px": size_delta,
                "exceeds_pre_tap_limit": exceeds,
            }
            bounds_drift.append(
                {
                    "matched_by": matched_by,
                    "class_name": new.class_name,
                    "short_class": new.short_class,
                    "path": new.path,
                    "resource_id": new.resource_id or old.resource_id,
                    "text": new.text or old.text,
                    "content_desc": new.content_desc or old.content_desc,
                    "before_bounds": list(old.bounds),
                    "after_bounds": list(new.bounds),
                    "center_shift_px": shift_px,
                    "size_delta_px": size_delta,
                    "exceeds_pre_tap_limit": exceeds,
                    "interactive": old.interactive or new.interactive,
                    "severity": "high" if (exceeds and (old.interactive or new.interactive)) else "medium",
                }
            )
        if old.enabled != new.enabled:
            changes["enabled"] = {"before": old.enabled, "after": new.enabled}
        if old.clickable != new.clickable:
            changes["clickable"] = {"before": old.clickable, "after": new.clickable}
        if old.checked != new.checked:
            changes["checked"] = {"before": old.checked, "after": new.checked}

        if changes:
            modified.append(
                {
                    "matched_by": matched_by,
                    "before": old.to_dict(),
                    "after": new.to_dict(),
                    "changes": changes,
                }
            )
        else:
            unchanged_count += 1

    for ai, new in enumerate(a_nodes):
        if ai not in a_used:
            added.append(new.to_dict())

    interactive_removed = [r for r in removed if r["interactive"]]
    interactive_bounds_exceeded = [
        b for b in bounds_drift if b["exceeds_pre_tap_limit"] and b["interactive"]
    ]
    before_interactive = max(1, sum(1 for n in b_nodes if n.interactive))

    weighted = (
        len(interactive_removed) * 1.4
        + len(resource_id_drift) * 1.2
        + len(content_desc_drift) * 0.8
        + len(interactive_bounds_exceeded) * 0.7
        + text_drifts * 0.45
        + len(added) * 0.15
    )
    ratio_comp = min(65.0, (weighted / before_interactive) * 55.0)
    abs_comp = min(
        45.0,
        len(interactive_removed) * 11.0
        + len(resource_id_drift) * 10.0
        + len(content_desc_drift) * 6.0
        + len(interactive_bounds_exceeded) * 5.0
        + text_drifts * 3.0,
    )
    drift_score = (
        0.0
        if not (added or removed or modified)
        else min(100.0, round(ratio_comp + abs_comp * 0.65, 1))
    )
    level = _drift_level(drift_score)
    breaking = bool(
        drift_score >= 45.0
        or len(interactive_removed) > 0
        or any(r["severity"] == "critical" for r in resource_id_drift)
    )

    before_pkgs = sorted({n.package for n in b_nodes if n.package})
    after_pkgs = sorted({n.package for n in a_nodes if n.package})

    return {
        "schema_version": UITREE_AUDIT_SCHEMA_VERSION,
        "changed": bool(added or removed or modified),
        "breaking": breaking,
        "drift_score": drift_score,
        "drift_level": level,
        "pre_tap_shift_limit_px": bounds_shift_threshold_px,
        "before_packages": before_pkgs,
        "after_packages": after_pkgs,
        "summary": {
            "before_nodes": len(b_nodes),
            "after_nodes": len(a_nodes),
            "added_count": len(added),
            "removed_count": len(removed),
            "removed_interactive_count": len(interactive_removed),
            "modified_count": len(modified),
            "unchanged_count": unchanged_count,
            "resource_id_drifts": len(resource_id_drift),
            "content_desc_drifts": len(content_desc_drift),
            "bounds_drifts": len(bounds_drift),
            "bounds_exceeding_pre_tap_limit": len(interactive_bounds_exceeded),
            "text_drifts": text_drifts,
            "hierarchy_path_drifts": path_drifts,
        },
        "drift_inventory": {
            "resource_id": resource_id_drift,
            "content_desc": content_desc_drift,
            "bounds": bounds_drift,
        },
        "added": added,
        "removed": removed,
        "modified": modified,
    }


# ---------- Automation Playbook Static Selector & Safety Linter ----------


def _load_playbook_payload(playbook: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = playbook
    if isinstance(raw, Path):
        if not raw.is_file():
            raise InvalidArgsError(f"Playbook file not found: {raw}")
        raw = raw.read_text(encoding="utf-8")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise InvalidArgsError("Playbook input must not be empty")
        if not stripped.startswith(("[", "{")):
            cand = Path(stripped)
            if cand.is_file():
                stripped = cand.read_text(encoding="utf-8")
            else:
                raise InvalidArgsError(f"Playbook input is neither JSON nor an existing file: {playbook!r}")
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Invalid playbook JSON: {exc}") from exc

    meta: dict[str, Any] = {}
    if isinstance(raw, dict):
        meta = {k: v for k, v in raw.items() if k not in {"steps", "actions", "trace"}}
        steps = raw.get("steps") if isinstance(raw.get("steps"), list) else (
            raw.get("actions") if isinstance(raw.get("actions"), list) else raw.get("trace")
        )
        if not isinstance(steps, list):
            raise InvalidArgsError("Playbook JSON object must contain a 'steps', 'actions', or 'trace' array")
    elif isinstance(raw, list):
        steps = raw
    else:
        raise InvalidArgsError(f"Unsupported playbook type: {type(playbook).__name__}")

    if not steps:
        raise InvalidArgsError("Playbook must contain at least one step")
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise InvalidArgsError(f"Playbook step[{idx}] must be an object")
    return steps, meta


def _step_action_name(step: dict[str, Any]) -> str:
    return str(step.get("action") or step.get("command") or step.get("op") or "").strip().lower()


def _step_selector_text(step: dict[str, Any]) -> str:
    parts: list[str] = []
    for k in ("locator", "selector", "ref", "target", "resource_id", "id", "content_desc", "text", "label", "name", "description", "url"):
        val = step.get(k)
        if val is not None and str(val).strip():
            parts.append(str(val).strip())
    return " ".join(parts)


def _has_human_gate(step: dict[str, Any], meta: dict[str, Any]) -> bool:
    for container in (step, meta):
        for key in _HUMAN_GATE_KEYS:
            if container.get(key) is True:
                return True
        gate = container.get("gate")
        if isinstance(gate, dict) and (gate.get("human") is True or gate.get("confirm") is True):
            return True
    return False


def _has_fallback_guard(step: dict[str, Any]) -> bool:
    for key in _FALLBACK_KEYS:
        val = step.get(key)
        if val is not None and val is not False and val != "" and val != []:
            return True
    return False


def _extract_selector_id_or_desc(step: dict[str, Any]) -> tuple[str | None, str | None]:
    rid = str(step.get("resource_id") or step.get("id") or "").strip() or None
    desc = str(step.get("content_desc") or "").strip() or None
    loc = str(step.get("locator") or step.get("selector") or "").strip()
    if loc:
        if not rid:
            m_id = re.search(r"(?:id=|resource-id=|resource_id=)([^\s\]]+)", loc)
            if m_id:
                rid = m_id.group(1).strip("'\"")
        if not desc:
            m_desc = re.search(r"(?:desc=|content-desc=|content_desc=)(?:\"([^\"]+)\"|'([^']+)'|([^\s\]]+))", loc)
            if m_desc:
                desc = next((g for g in m_desc.groups() if g), None)
    return rid, desc


def lint_automation_playbook(
    playbook: Any,
    *,
    uitree_diff: dict[str, Any] | None = None,
    after_xml: str | Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Statically lint a mobile automation playbook for fragile selectors and missing safety gates."""
    steps, meta = _load_playbook_payload(playbook)
    findings: list[dict[str, Any]] = []

    def add_finding(
        *,
        step_index: int | None,
        rule_id: str,
        severity: str,
        message: str,
        suggestion: str,
        action: str = "",
        evidence: str = "",
    ) -> None:
        findings.append(
            {
                "step_index": step_index,
                "rule_id": rule_id,
                "severity": severity,
                "action": action,
                "message": message,
                "evidence": evidence,
                "suggestion": suggestion,
            }
        )

    # Index optional XML / diff targets for cross-checking drifted selectors
    removed_ids: set[str] = set()
    drifted_ids: dict[str, str] = {}
    drifted_descs: dict[str, str] = {}
    after_ids: set[str] = set()
    if uitree_diff:
        for rem in uitree_diff.get("removed", []):
            if rem.get("resource_id"):
                removed_ids.add(str(rem["resource_id"]))
        for item in uitree_diff.get("drift_inventory", {}).get("resource_id", []):
            if item.get("before_id"):
                drifted_ids[str(item["before_id"])] = str(item.get("after_id") or "")
        for item in uitree_diff.get("drift_inventory", {}).get("content_desc", []):
            if item.get("before_desc"):
                drifted_descs[str(item["before_desc"])] = str(item.get("after_desc") or "")
    if after_xml is not None:
        for node in parse_android_hierarchy_xml(after_xml):
            if node.resource_id:
                after_ids.add(node.resource_id)

    mutating_count = 0
    has_any_verify_or_fallback = bool(meta.get("fallback") or meta.get("on_error") or meta.get("stop_on_error") is True)

    for idx, step in enumerate(steps):
        action = _step_action_name(step)
        locator = str(step.get("locator") or step.get("selector") or "").strip()
        ref = str(step.get("ref") or "").strip()
        rid, desc = _extract_selector_id_or_desc(step)
        text_val = str(step.get("text") or step.get("label") or "").strip()
        has_semantic_anchor = bool(rid or desc or text_val or (locator and not _GENERIC_ROLE_ONLY_RE.match(locator)))

        if action in _MUTATING_ACTIONS:
            mutating_count += 1
        if action in _VERIFY_OR_RECOVER_ACTIONS or _has_fallback_guard(step):
            has_any_verify_or_fallback = True

        # Rule 1: Pure coordinate click / tap_xy / tap_rel without semantic anchor
        has_xy = step.get("x") is not None and step.get("y") is not None
        has_rel = step.get("rx") is not None and step.get("ry") is not None
        if action in {"tap_xy", "tap_rel", "click_xy"} or (
            action in {"tap", "click", "long_press"} and (has_xy or has_rel) and not (locator or ref or rid or desc or text_val)
        ):
            coord_ev = (
                f"({step.get('x')},{step.get('y')})"
                if has_xy
                else f"rel({step.get('rx')},{step.get('ry')})"
            )
            add_finding(
                step_index=idx,
                rule_id="RAW_COORDINATE_TAP",
                severity="high",
                action=action,
                message=f"Step {idx} uses pure coordinate tap {coord_ev} without semantic locator or scoped ref",
                evidence=coord_ev,
                suggestion="Replace pixel/relative coordinates with a resource-id, content-desc, or scoped @snap:eXX locator.",
            )
        elif action in {"swipe", "swipe_xy"} and all(step.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
            add_finding(
                step_index=idx,
                rule_id="RAW_COORDINATE_TAP",
                severity="medium",
                action=action,
                message=f"Step {idx} uses hardcoded pixel swipe coordinates ({step.get('x1')},{step.get('y1')})->({step.get('x2')},{step.get('y2')})",
                evidence=f"{step.get('x1')},{step.get('y1')}->{step.get('x2')},{step.get('y2')}",
                suggestion="Prefer directional swipe ('up'/'down'/'left'/'right') or container-anchored scroll.",
            )

        # Rule 2: Fragile unanchored index / XPath / bare unscoped ref / generic View without anchor
        if ref and _BARE_REF_RE.match(ref):
            add_finding(
                step_index=idx,
                rule_id="FRAGILE_UNANCHORED_INDEX",
                severity="high",
                action=action,
                message=f"Step {idx} uses bare unscoped ref {ref!r} without @<snapshot_id>: prefix",
                evidence=ref,
                suggestion="Use a snapshot-scoped ref ('@snap-1-0001:e03') or stable semantic locator.",
            )

        has_index_field = step.get("index") is not None or step.get("nth") is not None or step.get("instance") is not None
        if locator and _FRAGILE_INDEX_RE.search(locator) and not (rid or desc or ("name=" in locator) or ("text=" in locator)):
            add_finding(
                step_index=idx,
                rule_id="FRAGILE_UNANCHORED_INDEX",
                severity="high",
                action=action,
                message=f"Step {idx} relies on fragile unanchored index selector {locator!r}",
                evidence=locator,
                suggestion="Anchor selector with resource-id, content-desc, or exact visible text before indexing.",
            )
        elif has_index_field and not has_semantic_anchor:
            add_finding(
                step_index=idx,
                rule_id="FRAGILE_UNANCHORED_INDEX",
                severity="high",
                action=action,
                message=f"Step {idx} selects control by bare numeric index without resource-id/text/content-desc anchor",
                evidence=f"index={step.get('index', step.get('nth', step.get('instance')))}",
                suggestion="Add a stable resource_id, content_desc, or text anchor to avoid list-order drift.",
            )
        elif locator and _GENERIC_ROLE_ONLY_RE.match(locator) and not (rid or desc or text_val):
            add_finding(
                step_index=idx,
                rule_id="FRAGILE_UNANCHORED_INDEX",
                severity="medium",
                action=action,
                message=f"Step {idx} targets generic layout container {locator!r} without semantic attributes",
                evidence=locator,
                suggestion="Bind to a specific child resource_id or accessibility content-desc.",
            )

        # Rule 3: Missing timeout or fallback/postcondition guard
        if action in _WAIT_ACTIONS:
            raw_to = step.get("timeout_s") if step.get("timeout_s") is not None else step.get("timeout")
            if action == "sleep":
                add_finding(
                    step_index=idx,
                    rule_id="MISSING_TIMEOUT_OR_FALLBACK",
                    severity="medium",
                    action=action,
                    message=f"Step {idx} uses blind sleep instead of deterministic wait/wait_stable with timeout",
                    evidence=str(step.get("seconds", step.get("ms", ""))),
                    suggestion="Replace sleep with wait_stable or wait_until with explicit timeout_s and UI condition.",
                )
            elif raw_to is None:
                add_finding(
                    step_index=idx,
                    rule_id="MISSING_TIMEOUT_OR_FALLBACK",
                    severity="high",
                    action=action,
                    message=f"Step {idx} ({action}) is missing an explicit timeout_s/timeout bound",
                    evidence=action,
                    suggestion="Declare explicit timeout_s (e.g. 5.0-15.0) and an on_error/fallback handler.",
                )
            else:
                try:
                    to_val = float(raw_to)
                    if to_val <= 0 or to_val > 120:
                        add_finding(
                            step_index=idx,
                            rule_id="MISSING_TIMEOUT_OR_FALLBACK",
                            severity="medium",
                            action=action,
                            message=f"Step {idx} ({action}) has unsafe timeout value {raw_to!r} (recommended 1..120s)",
                            evidence=str(raw_to),
                            suggestion="Set timeout_s to a bounded positive duration (e.g. 10.0s).",
                        )
                except (TypeError, ValueError):
                    add_finding(
                        step_index=idx,
                        rule_id="MISSING_TIMEOUT_OR_FALLBACK",
                        severity="high",
                        action=action,
                        message=f"Step {idx} ({action}) has non-numeric timeout {raw_to!r}",
                        evidence=str(raw_to),
                        suggestion="Provide a numeric timeout_s value.",
                    )
        elif action in {"launch", "launch_app", "open_url"}:
            next_action = _step_action_name(steps[idx + 1]) if idx + 1 < len(steps) else ""
            if next_action not in _VERIFY_OR_RECOVER_ACTIONS and not _has_fallback_guard(step):
                add_finding(
                    step_index=idx,
                    rule_id="MISSING_TIMEOUT_OR_FALLBACK",
                    severity="medium",
                    action=action,
                    message=f"Step {idx} ({action}) is not followed by a wait/assert step or fallback condition",
                    evidence=str(step.get("app") or step.get("url") or action),
                    suggestion="Follow launch/open_url with wait_stable/assert_ui (with timeout_s) or specify fallback.",
                )

        # Rule 4: High-risk submit/payment/transfer/delete node without explicit human confirmation gate
        combined_text = _step_selector_text(step)
        if action in _MUTATING_ACTIONS and _HIGH_RISK_RE.search(combined_text):
            if not _has_human_gate(step, meta):
                hit = _HIGH_RISK_RE.search(combined_text)
                matched_tok = hit.group(0) if hit else combined_text[:40]
                add_finding(
                    step_index=idx,
                    rule_id="HIGH_RISK_NO_HUMAN_GATE",
                    severity="critical",
                    action=action,
                    message=f"Step {idx} triggers high-risk action ({matched_tok!r}) without an explicit human confirmation gate",
                    evidence=combined_text[:120],
                    suggestion="Set require_human_confirm: true (or manual takeover gate) before dispatching payment/submit/delete actions.",
                )

        # Rule 5: Cross-check selector against uitree_diff / after_xml
        if rid:
            if rid in drifted_ids:
                new_id = drifted_ids[rid]
                add_finding(
                    step_index=idx,
                    rule_id="DRIFTED_SELECTOR_TARGET",
                    severity="critical",
                    action=action,
                    message=f"Step {idx} targets resource-id {rid!r} which drifted to {new_id or '(removed)'!r}",
                    evidence=rid,
                    suggestion=f"Update selector resource_id to {new_id!r}." if new_id else "Inspect updated XML dump to re-anchor this step.",
                )
            elif rid in removed_ids or (after_ids and rid not in after_ids):
                add_finding(
                    step_index=idx,
                    rule_id="DRIFTED_SELECTOR_TARGET",
                    severity="critical",
                    action=action,
                    message=f"Step {idx} targets resource-id {rid!r} which is absent in the updated UI tree",
                    evidence=rid,
                    suggestion="Re-capture the target screen XML and update the selector before executing.",
                )
        if desc and desc in drifted_descs:
            new_desc = drifted_descs[desc]
            add_finding(
                step_index=idx,
                rule_id="DRIFTED_SELECTOR_TARGET",
                severity="high",
                action=action,
                message=f"Step {idx} targets content-desc {desc!r} which drifted to {new_desc!r}",
                evidence=desc,
                suggestion=f"Update content-desc matcher to {new_desc!r} or switch to a stable resource-id.",
            )

    # Playbook-level fallback/verification guard check
    if mutating_count > 0 and not has_any_verify_or_fallback:
        add_finding(
            step_index=None,
            rule_id="MISSING_TIMEOUT_OR_FALLBACK",
            severity="medium",
            action="playbook",
            message=f"Playbook executes {mutating_count} mutating step(s) with zero wait/assert/fallback conditions",
            evidence=f"mutating_steps={mutating_count}",
            suggestion="Add wait_stable/assert_ui postconditions and explicit on_error/fallback or stop_on_error=true.",
        )

    sev_counts = Counter(f["severity"] for f in findings)
    rule_counts = Counter(f["rule_id"] for f in findings)

    penalty = (
        sev_counts.get("critical", 0) * 28
        + sev_counts.get("high", 0) * 16
        + sev_counts.get("medium", 0) * 8
        + sev_counts.get("low", 0) * 3
    )
    lint_score = max(0, min(100, 100 - penalty))
    grade = "A" if lint_score >= 90 else ("B" if lint_score >= 75 else ("C" if lint_score >= 60 else ("D" if lint_score >= 40 else "F")))
    passed = (
        len(findings) == 0
        if strict
        else (sev_counts.get("critical", 0) == 0 and sev_counts.get("high", 0) == 0)
    )

    return {
        "schema_version": UITREE_AUDIT_SCHEMA_VERSION,
        "passed": passed,
        "strict": strict,
        "lint_score": lint_score,
        "grade": grade,
        "step_count": len(steps),
        "mutating_step_count": mutating_count,
        "finding_count": len(findings),
        "counts_by_severity": {
            "critical": sev_counts.get("critical", 0),
            "high": sev_counts.get("high", 0),
            "medium": sev_counts.get("medium", 0),
            "low": sev_counts.get("low", 0),
        },
        "counts_by_rule": dict(sorted(rule_counts.items())),
        "findings": findings,
    }


# ---------- Unified Audit Report & Zero-CDN Offline HTML Audit Card ----------


def _safe_json_for_script(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_uitree_audit_html(report: dict[str, Any], *, title: str | None = None) -> str:
    """Render a standalone zero-CDN offline HTML audit card for UI tree diff + playbook lint."""
    doc_title = title or str(report.get("title") or "agent-mobile-auto UI Tree Diff & Playbook Audit Card")
    generated_at = str(report.get("generated_at") or datetime.now(UTC).isoformat())
    overall_ok = bool(report.get("ok", True))
    grade = str(report.get("grade") or "A")
    diff = report.get("uitree_diff")
    lint = report.get("playbook_lint")

    drift_score = float(diff.get("drift_score", 0.0)) if isinstance(diff, dict) else 0.0
    lint_score = int(lint.get("lint_score", 100)) if isinstance(lint, dict) else 100
    d_sum = diff.get("summary", {}) if isinstance(diff, dict) else {}
    l_sev = lint.get("counts_by_severity", {}) if isinstance(lint, dict) else {}

    status_label = "PASS" if overall_ok else "AUDIT FAILED"
    status_cls = "ok" if overall_ok else ("err" if (l_sev.get("critical", 0) > 0 or drift_score >= 45) else "warn")

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(doc_title)}</title>
  <style>
    :root {{
      --bg: #0b1120;
      --surface: #121b30;
      --panel: #17233f;
      --border: #26365c;
      --text: #e6eefc;
      --muted: #93a5c8;
      --accent: #38bdf8;
      --ok: #34d399;
      --warn: #fbbf24;
      --err: #fb7185;
      --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      --sans: system-ui, -apple-system, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: var(--bg); color: var(--text); font-family: var(--sans); line-height: 1.5; }}
    .wrap {{ max-width: 1240px; margin: 0 auto; padding: 24px 20px 52px; }}
    .header {{
      background: linear-gradient(135deg, #14203b 0%, #0e162a 100%);
      border: 1px solid var(--border); border-radius: 14px; padding: 20px 24px; margin-bottom: 18px;
    }}
    .header-top {{ display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; align-items: center; }}
    h1 {{ margin: 0; font-size: 20px; font-weight: 700; }}
    .meta {{ margin-top: 8px; display: flex; flex-wrap: wrap; gap: 16px; font-size: 12.5px; color: var(--muted); font-family: var(--mono); }}
    .pill {{
      display: inline-flex; align-items: center; padding: 4px 11px; border-radius: 999px;
      font-size: 12px; font-weight: 600; font-family: var(--mono);
      border: 1px solid var(--border); background: var(--panel); color: var(--accent);
    }}
    .pill.ok {{ color: var(--ok); border-color: rgba(52,211,153,0.45); background: rgba(52,211,153,0.12); }}
    .pill.warn {{ color: var(--warn); border-color: rgba(251,191,36,0.45); background: rgba(251,191,36,0.12); }}
    .pill.err {{ color: var(--err); border-color: rgba(251,113,133,0.45); background: rgba(251,113,133,0.12); }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px; }}
    .kpi {{ background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
    .kpi-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }}
    .kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; font-family: var(--mono); }}
    .kpi-val.ok {{ color: var(--ok); }}
    .kpi-val.warn {{ color: var(--warn); }}
    .kpi-val.err {{ color: var(--err); }}
    .toolbar {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 16px; }}
    .search {{
      flex: 1 1 260px; background: var(--surface); border: 1px solid var(--border); color: var(--text);
      border-radius: 10px; padding: 9px 12px; font-size: 13px;
    }}
    .chips {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .chip {{
      cursor: pointer; background: var(--surface); border: 1px solid var(--border); color: var(--muted);
      border-radius: 999px; padding: 6px 12px; font-size: 12px; font-family: var(--mono);
    }}
    .chip.active {{ background: rgba(56,189,248,0.16); color: var(--accent); border-color: var(--accent); }}
    .grid {{ display: grid; gap: 16px; }}
    .panel {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; overflow: hidden; }}
    .panel-head {{
      padding: 12px 16px; background: var(--panel); border-bottom: 1px solid var(--border);
      display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600;
    }}
    .panel-body {{ padding: 14px 16px; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid rgba(38,54,92,0.65); vertical-align: top; }}
    th {{ font-size: 11px; text-transform: uppercase; color: var(--muted); font-family: var(--mono); }}
    code {{ font-family: var(--mono); font-size: 11.5px; color: #dbeafe; background: #080d1a; padding: 2px 5px; border-radius: 5px; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-family: var(--mono); font-weight: 600; margin-right: 4px; }}
    .badge.critical, .badge.removed {{ color: var(--err); background: rgba(251,113,133,0.15); }}
    .badge.high, .badge.warn {{ color: var(--warn); background: rgba(251,191,36,0.15); }}
    .badge.medium, .badge.added {{ color: var(--accent); background: rgba(56,189,248,0.15); }}
    .badge.low, .badge.ok {{ color: var(--ok); background: rgba(52,211,153,0.15); }}
    .empty {{ padding: 24px; text-align: center; color: var(--muted); font-size: 13px; }}
    footer {{ margin-top: 24px; color: var(--muted); font-size: 12px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="header">
      <div class="header-top">
        <h1>{html.escape(doc_title)}</h1>
        <div>
          <span class="pill">Zero-CDN Offline Audit Card</span>
          <span class="pill {status_cls}">{html.escape(status_label)} · Grade {html.escape(grade)}</span>
        </div>
      </div>
      <div class="meta">
        <span>Schema: {html.escape(UITREE_AUDIT_SCHEMA_VERSION)}</span>
        <span>Generated: {html.escape(generated_at)}</span>
        <span>UI Drift Score: {drift_score}</span>
        <span>Playbook Lint Score: {lint_score}/100</span>
      </div>
    </header>

    <section class="kpis">
      <div class="kpi"><div class="kpi-label">UI Drift Score</div><div class="kpi-val {"err" if drift_score >= 45 else ("warn" if drift_score >= 20 else "ok")}">{drift_score}</div></div>
      <div class="kpi"><div class="kpi-label">resource-id Drift</div><div class="kpi-val {"err" if d_sum.get("resource_id_drifts", 0) else "ok"}">{d_sum.get("resource_id_drifts", 0)}</div></div>
      <div class="kpi"><div class="kpi-label">content-desc Drift</div><div class="kpi-val {"warn" if d_sum.get("content_desc_drifts", 0) else "ok"}">{d_sum.get("content_desc_drifts", 0)}</div></div>
      <div class="kpi"><div class="kpi-label">bounds Drift (&gt;24px)</div><div class="kpi-val {"warn" if d_sum.get("bounds_exceeding_pre_tap_limit", 0) else "ok"}">{d_sum.get("bounds_drifts", 0)} ({d_sum.get("bounds_exceeding_pre_tap_limit", 0)})</div></div>
      <div class="kpi"><div class="kpi-label">Lint Critical/High</div><div class="kpi-val {"err" if l_sev.get("critical", 0) else ("warn" if l_sev.get("high", 0) else "ok")}">{l_sev.get("critical", 0)} / {l_sev.get("high", 0)}</div></div>
      <div class="kpi"><div class="kpi-label">Lint Score</div><div class="kpi-val {"ok" if lint_score >= 80 else ("warn" if lint_score >= 60 else "err")}">{lint_score}</div></div>
    </section>

    <section class="toolbar">
      <input id="q" class="search" type="search" placeholder="Filter by rule ID, resource-id, content-desc, path, or suggestion..." />
      <div class="chips" id="tabs">
        <button class="chip active" data-tab="all">all</button>
        <button class="chip" data-tab="lint">playbook-lint</button>
        <button class="chip" data-tab="drifts">drift-inventory</button>
        <button class="chip" data-tab="tree">added-removed</button>
      </div>
    </section>

    <main id="content" class="grid"></main>

    <footer>
      <span>agent-mobile-auto · Android UI Tree Diff &amp; Playbook Static Linter</span>
      <span>100% Offline Self-Contained HTML · Zero External CDNs</span>
    </footer>
  </div>

  <script id="audit-data" type="application/json">{_safe_json_for_script(report)}</script>
  <script>
    (function () {{
      var data = JSON.parse(document.getElementById('audit-data').textContent || '{{}}');
      var state = {{ tab: 'all', query: '' }};
      var root = document.getElementById('content');
      var search = document.getElementById('q');
      var tabs = document.getElementById('tabs');

      Array.prototype.forEach.call(tabs.children, function (btn) {{
        btn.addEventListener('click', function () {{
          state.tab = btn.getAttribute('data-tab');
          Array.prototype.forEach.call(tabs.children, function (c) {{
            c.classList.toggle('active', c.getAttribute('data-tab') === state.tab);
          }});
          render();
        }});
      }});
      search.addEventListener('input', function () {{
        state.query = String(search.value || '').trim().toLowerCase();
        render();
      }});

      function match(obj) {{
        if (!state.query) return true;
        return JSON.stringify(obj).toLowerCase().indexOf(state.query) !== -1;
      }}
      function el(tag, cls, txt) {{
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (txt !== undefined && txt !== null) n.textContent = String(txt);
        return n;
      }}
      function makePanel(t, r) {{
        var p = el('section', 'panel');
        var h = el('div', 'panel-head');
        h.appendChild(el('span', '', t));
        h.appendChild(el('span', '', r));
        var b = el('div', 'panel-body');
        p.appendChild(h);
        p.appendChild(b);
        return {{ panel: p, body: b }};
      }}
      function makeTable(headers, rows) {{
        var t = el('table');
        var th = el('thead');
        var hr = el('tr');
        headers.forEach(function (h) {{ hr.appendChild(el('th', '', h)); }});
        th.appendChild(hr);
        t.appendChild(th);
        var tb = el('tbody');
        rows.forEach(function (r) {{ tb.appendChild(r); }});
        t.appendChild(tb);
        return t;
      }}

      function renderLint() {{
        var lint = data.playbook_lint;
        if (!lint) return null;
        var items = (lint.findings || []).filter(match);
        var box = makePanel('Automation Playbook Static Lint Findings', items.length + ' finding(s)');
        if (!items.length) {{
          box.body.appendChild(el('div', 'empty', 'No lint findings match current filter.'));
          return box.panel;
        }}
        var rows = items.map(function (f) {{
          var tr = el('tr');
          var td0 = el('td');
          td0.appendChild(el('span', 'badge ' + f.severity, String(f.severity || 'info').toUpperCase()));
          td0.appendChild(el('code', '', f.rule_id || ''));
          tr.appendChild(td0);
          tr.appendChild(el('td', '', f.step_index === null || f.step_index === undefined ? 'playbook' : '#' + f.step_index));
          tr.appendChild(el('td', '', f.message || ''));
          var td3 = el('td');
          td3.appendChild(el('code', '', f.evidence || '—'));
          tr.appendChild(td3);
          tr.appendChild(el('td', '', f.suggestion || ''));
          return tr;
        }});
        box.body.appendChild(makeTable(['Severity / Rule', 'Step', 'Finding', 'Evidence', 'Fix Suggestion'], rows));
        return box.panel;
      }}

      function renderDrifts() {{
        var diff = data.uitree_diff;
        if (!diff) return null;
        var inv = diff.drift_inventory || {{}};
        var rows = [];
        (inv.resource_id || []).forEach(function (d) {{
          rows.push({{ type: 'resource-id', severity: d.severity, path: d.path_after, before: d.before_id || '(none)', after: d.after_id || '(none)', note: d.text || d.content_desc || d.short_class }});
        }});
        (inv.content_desc || []).forEach(function (d) {{
          rows.push({{ type: 'content-desc', severity: d.severity, path: d.path, before: d.before_desc || '(none)', after: d.after_desc || '(none)', note: d.resource_id || d.short_class }});
        }});
        (inv.bounds || []).forEach(function (d) {{
          rows.push({{ type: 'bounds', severity: d.severity, path: d.path, before: JSON.stringify(d.before_bounds), after: JSON.stringify(d.after_bounds), note: 'shift=' + d.center_shift_px + 'px' + (d.exceeds_pre_tap_limit ? ' (>24px!)' : '') }});
        }});
        rows = rows.filter(match);
        var box = makePanel('Android UI Tree Drift Inventory (resource-id / content-desc / bounds)', rows.length + ' drift(s)');
        if (!rows.length) {{
          box.body.appendChild(el('div', 'empty', 'No attribute/bounds drifts match current filter.'));
          return box.panel;
        }}
        var trs = rows.map(function (r) {{
          var tr = el('tr');
          var td0 = el('td');
          td0.appendChild(el('span', 'badge ' + r.severity, r.type));
          tr.appendChild(td0);
          var td1 = el('td');
          td1.appendChild(el('code', '', r.path || ''));
          tr.appendChild(td1);
          tr.appendChild(el('td', '', r.before));
          tr.appendChild(el('td', '', r.after));
          tr.appendChild(el('td', '', r.note));
          return tr;
        }});
        box.body.appendChild(makeTable(['Drift Type', 'Tree Path', 'Before', 'After', 'Context / Delta'], trs));
        return box.panel;
      }}

      function renderTree() {{
        var diff = data.uitree_diff;
        if (!diff) return null;
        var rows = [];
        (diff.removed || []).forEach(function (n) {{ rows.push({{ kind: 'removed', node: n }}); }});
        (diff.added || []).forEach(function (n) {{ rows.push({{ kind: 'added', node: n }}); }});
        rows = rows.filter(match);
        var box = makePanel('Added & Removed Android UI Controls', rows.length + ' node(s)');
        if (!rows.length) {{
          box.body.appendChild(el('div', 'empty', 'No added or removed controls match current filter.'));
          return box.panel;
        }}
        var trs = rows.map(function (item) {{
          var n = item.node;
          var tr = el('tr');
          var td0 = el('td');
          td0.appendChild(el('span', 'badge ' + item.kind, item.kind.toUpperCase()));
          tr.appendChild(td0);
          var td1 = el('td');
          td1.appendChild(el('code', '', n.path || ''));
          tr.appendChild(td1);
          tr.appendChild(el('td', '', n.resource_id || '—'));
          tr.appendChild(el('td', '', n.text || n.content_desc || '—'));
          tr.appendChild(el('td', '', JSON.stringify(n.bounds || [])));
          return tr;
        }});
        box.body.appendChild(makeTable(['Change', 'Tree Path', 'resource-id', 'text / content-desc', 'bounds'], trs));
        return box.panel;
      }}

      function render() {{
        root.textContent = '';
        var sections = [];
        if (state.tab === 'all' || state.tab === 'lint') sections.push(renderLint());
        if (state.tab === 'all' || state.tab === 'drifts') sections.push(renderDrifts());
        if (state.tab === 'all' || state.tab === 'tree') sections.push(renderTree());
        sections.filter(Boolean).forEach(function (s) {{ root.appendChild(s); }});
      }}
      render();
    }})();
  </script>
</body>
</html>
"""


def compile_uitree_audit_report(
    *,
    before_xml: str | Path | None = None,
    after_xml: str | Path | None = None,
    playbook: Any | None = None,
    strict: bool = False,
    bounds_shift_threshold_px: float = PRE_TAP_MAX_SHIFT_PX,
    title: str = "agent-mobile-auto UI Tree Diff & Playbook Audit Card",
    out_json_path: str | Path | None = None,
    out_html_path: str | Path | None = None,
    include_html: bool = False,
) -> dict[str, Any]:
    """Compile combined offline Android UI tree diff + playbook lint into JSON and zero-CDN HTML."""
    if (before_xml is None) != (after_xml is None):
        raise InvalidArgsError("Both before_xml and after_xml must be provided together for UI tree diffing")
    if before_xml is None and playbook is None:
        raise InvalidArgsError("Provide (before_xml, after_xml) and/or playbook to run audit")

    uitree_diff = (
        diff_android_uitree(
            before_xml,  # type: ignore[arg-type]
            after_xml,  # type: ignore[arg-type]
            bounds_shift_threshold_px=bounds_shift_threshold_px,
        )
        if before_xml is not None
        else None
    )
    playbook_lint = (
        lint_automation_playbook(
            playbook,
            uitree_diff=uitree_diff,
            after_xml=after_xml,
            strict=strict,
        )
        if playbook is not None
        else None
    )

    drift_score = float(uitree_diff["drift_score"]) if uitree_diff else 0.0
    lint_score = int(playbook_lint["lint_score"]) if playbook_lint else 100
    combined_score = round(
        (lint_score * 0.6 + max(0.0, 100.0 - drift_score) * 0.4)
        if (uitree_diff and playbook_lint)
        else (lint_score if playbook_lint else max(0.0, 100.0 - drift_score)),
        1,
    )
    grade = (
        "A"
        if combined_score >= 90
        else ("B" if combined_score >= 75 else ("C" if combined_score >= 60 else ("D" if combined_score >= 40 else "F")))
    )
    ok = (not uitree_diff["breaking"] if uitree_diff else True) and (
        bool(playbook_lint["passed"]) if playbook_lint else True
    )

    report = _scrub_value(
        {
            "schema_version": UITREE_AUDIT_SCHEMA_VERSION,
            "title": title,
            "generated_at": datetime.now(UTC).isoformat(),
            "ok": ok,
            "grade": grade,
            "combined_score": combined_score,
            "uitree_diff": uitree_diff,
            "playbook_lint": playbook_lint,
        }
    )

    html_doc = render_uitree_audit_html(report, title=title)
    out_json_str: str | None = None
    out_html_str: str | None = None

    if out_json_path is not None:
        jp = Path(out_json_path).resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        out_json_str = str(jp)

    if out_html_path is not None:
        hp = Path(out_html_path).resolve()
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(html_doc, encoding="utf-8")
        out_html_str = str(hp)

    result: dict[str, Any] = {
        "report": report,
        "html_bytes": len(html_doc.encode("utf-8")),
    }
    if out_json_str:
        result["out_json_path"] = out_json_str
    if out_html_str:
        result["out_html_path"] = out_html_str
    if include_html:
        result["html"] = html_doc
    return result
