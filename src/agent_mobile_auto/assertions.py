"""Deterministic UI snapshot diffing and assertion engine."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from agent_mobile_auto.errors import InvalidArgsError
from agent_mobile_auto.locators import resolve_locator
from agent_mobile_auto.snapshot import UIElement, UISnapshot, parse_ui_xml

SUPPORTED_ASSERTIONS = frozenset(
    {
        "text_exists",
        "text_absent",
        "id_exists",
        "role_count_gte",
        "bounds_within",
        "package_equals",
    }
)


def _coerce_bounds(raw: Any) -> tuple[int, int, int, int]:
    if isinstance(raw, dict):
        if all(k in raw for k in ("x1", "y1", "x2", "y2")):
            vals = (raw["x1"], raw["y1"], raw["x2"], raw["y2"])
        elif all(k in raw for k in ("left", "top", "right", "bottom")):
            vals = (raw["left"], raw["top"], raw["right"], raw["bottom"])
        else:
            raise InvalidArgsError(f"Invalid bounds object {raw!r}; expected x1/y1/x2/y2 or left/top/right/bottom")
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        vals = tuple(raw)  # type: ignore[assignment]
    else:
        raise InvalidArgsError(f"Invalid bounds {raw!r}; expected 4 integers [x1, y1, x2, y2]")
    try:
        x1, y1, x2, y2 = (int(v) for v in vals)
    except (TypeError, ValueError) as exc:
        raise InvalidArgsError(f"Bounds values must be integers, got {raw!r}") from exc
    if x2 < x1 or y2 < y1:
        raise InvalidArgsError(f"Invalid bounds coordinates {(x1, y1, x2, y2)}; expected x2>=x1 and y2>=y1")
    return (x1, y1, x2, y2)


def _snapshot_from_dict(
    data: dict[str, Any],
    *,
    platform: str = "android",
    device_id: str = "snapshot",
) -> UISnapshot:
    if isinstance(data.get("latest"), dict):
        outer_plat = str(data.get("platform") or platform)
        outer_dev = str(data.get("device_id") or device_id)
        inner = dict(data["latest"])
        inner.setdefault("platform", outer_plat)
        inner.setdefault("device_id", outer_dev)
        data = inner
    elif "ok" in data and isinstance(data.get("data"), dict):
        data = data["data"]

    raw_elements = data.get("elements")
    if not isinstance(raw_elements, list):
        raise InvalidArgsError("Snapshot dict must contain an 'elements' list or a 'latest' tracker object")

    seen_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    elements: list[UIElement] = []
    for idx, item in enumerate(raw_elements, 1):
        if not isinstance(item, dict):
            raise InvalidArgsError(f"Snapshot element[{idx - 1}] must be an object")
        role = str(item.get("role") or "View")
        raw_label = item.get("label") if item.get("label") is not None else item.get("text", "")
        label = str(raw_label or "")
        raw_rid = item.get("resource_id") if item.get("resource_id") is not None else item.get("id", "")
        res_id = str(raw_rid or "")
        ref = str(item.get("ref") or f"e{idx:02d}")
        raw_bounds = item.get("bounds", (0, 0, 0, 0))
        bounds = _coerce_bounds(raw_bounds)
        flags = tuple(str(f) for f in (item.get("flags") or ()))
        value = str(item.get("value") or "")
        raw_sk = item.get("semantic_key")
        if isinstance(raw_sk, (list, tuple)) and len(raw_sk) == 4:
            sk = (str(raw_sk[0]), str(raw_sk[1]), str(raw_sk[2]), int(raw_sk[3]))
        else:
            base = (res_id, role, label)
            occ = seen_counts[base]
            seen_counts[base] += 1
            sk = (res_id, role, label, occ)
        elements.append(
            UIElement(
                ref=ref,
                role=role,
                label=label,
                resource_id=res_id,
                bounds=bounds,
                flags=flags,
                value=value,
                semantic_key=sk,
            )
        )

    raw_sz = data.get("screen_size", (0, 0))
    if isinstance(raw_sz, (list, tuple)) and len(raw_sz) == 2:
        screen_size = (int(raw_sz[0]), int(raw_sz[1]))
    else:
        screen_size = (0, 0)

    return UISnapshot(
        device_id=str(data.get("device_id") or device_id),
        platform=str(data.get("platform") or platform),
        snapshot_id=str(data.get("snapshot_id") or "snap-0"),
        generation=int(data.get("generation", 0)),
        captured_at=str(data.get("captured_at") or ""),
        foreground_app=str(data.get("foreground_app") or ""),
        orientation=str(data.get("orientation") or "portrait"),
        screen_size=screen_size,
        elements=elements,
        lease_epoch=int(data.get("lease_epoch", 0)),
        raw_xml="",
    )


def coerce_snapshot(
    source: UISnapshot | dict[str, Any] | str,
    *,
    platform: str = "android",
    device_id: str = "snapshot",
) -> UISnapshot:
    """Normalize a ``UISnapshot``, serialized dict, JSON string, or XML string into ``UISnapshot``."""
    if isinstance(source, UISnapshot):
        return source
    if isinstance(source, dict):
        return _snapshot_from_dict(source, platform=platform, device_id=device_id)
    if isinstance(source, str):
        text = source.strip()
        if not text:
            raise InvalidArgsError("Snapshot text must not be empty")
        if text.startswith("<"):
            inferred_plat = "ios" if ("XCUIElementType" in text or "<AppiumAUT" in text) else platform
            return parse_ui_xml(
                text,
                platform=inferred_plat,
                device_id=device_id,
                snapshot_id="snap-xml",
                generation=0,
                foreground_app="",
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvalidArgsError(f"Snapshot string is neither XML nor valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise InvalidArgsError("Snapshot JSON must decode to an object")
        return _snapshot_from_dict(parsed, platform=platform, device_id=device_id)
    raise InvalidArgsError(f"Unsupported snapshot input type: {type(source).__name__}")


def load_snapshot(source: UISnapshot | dict[str, Any] | str | Path) -> UISnapshot:
    """Load a snapshot from a file path, dict, XML/JSON string, or ``UISnapshot``."""
    if isinstance(source, Path):
        if not source.is_file():
            raise InvalidArgsError(f"Snapshot file not found: {source}")
        return coerce_snapshot(source.read_text(encoding="utf-8"))
    if isinstance(source, str):
        stripped = source.strip()
        if stripped and not stripped.startswith(("<", "{", "[")):
            candidate = Path(stripped)
            if candidate.is_file():
                return coerce_snapshot(candidate.read_text(encoding="utf-8"))
    return coerce_snapshot(source)


def _stable_element_label(el: UIElement, idx: int, seen: dict[str, int]) -> str:
    if el.resource_id:
        base = f"id:{el.resource_id}"
    elif el.label:
        base = f"role_text:{el.role}:{el.label}"
    elif el.ref:
        base = f"ref:{el.ref}"
    else:
        base = f"role:{el.role}#{idx}"
    occ = seen[base]
    seen[base] += 1
    return base if occ == 0 else f"{base}#{occ}"


def diff_snapshots(
    before: UISnapshot | dict[str, Any] | str,
    after: UISnapshot | dict[str, Any] | str,
) -> dict[str, Any]:
    """Compute deterministic added, removed, and modified UI elements between two snapshots.

    Elements are matched deterministically in three priority passes:
    1. ``resource_id`` (exact ``(resource_id, role, label)`` first, then remaining same ``resource_id``)
    2. ``role + text`` (for elements without conflicting ``resource_id`` and with non-empty label)
    3. ``ref`` (for remaining elements sharing ``ref`` and compatible role/unlabeled state)
    """
    b_snap = coerce_snapshot(before)
    a_snap = coerce_snapshot(after)
    b_elems = b_snap.elements
    a_elems = a_snap.elements

    b_to_a: dict[int, tuple[int, str]] = {}
    a_used: set[int] = set()

    # Pass 1a: exact (resource_id, role, label)
    a_exact_id: dict[tuple[str, str, str], deque[int]] = defaultdict(deque)
    for a_idx, el in enumerate(a_elems):
        if el.resource_id:
            a_exact_id[(el.resource_id, el.role, el.label)].append(a_idx)

    for b_idx, el in enumerate(b_elems):
        if not el.resource_id:
            continue
        q = a_exact_id.get((el.resource_id, el.role, el.label))
        if q:
            a_idx = q.popleft()
            b_to_a[b_idx] = (a_idx, "resource_id")
            a_used.add(a_idx)

    # Pass 1b: remaining elements sharing non-empty resource_id
    a_by_id: dict[str, deque[int]] = defaultdict(deque)
    for a_idx, el in enumerate(a_elems):
        if a_idx not in a_used and el.resource_id:
            a_by_id[el.resource_id].append(a_idx)

    for b_idx, el in enumerate(b_elems):
        if b_idx in b_to_a or not el.resource_id:
            continue
        q = a_by_id.get(el.resource_id)
        if q:
            a_idx = q.popleft()
            b_to_a[b_idx] = (a_idx, "resource_id")
            a_used.add(a_idx)

    # Pass 2: (role, label) for remaining elements without conflicting resource_ids
    a_by_role_text: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    for a_idx, el in enumerate(a_elems):
        if a_idx not in a_used and not el.resource_id and el.label:
            a_by_role_text[(el.role, el.label)].append(a_idx)

    for b_idx, el in enumerate(b_elems):
        if b_idx in b_to_a or el.resource_id or not el.label:
            continue
        q = a_by_role_text.get((el.role, el.label))
        if q:
            a_idx = q.popleft()
            b_to_a[b_idx] = (a_idx, "role+text")
            a_used.add(a_idx)

    # Pass 3: ref fallback for remaining elements when resource_ids do not conflict
    a_by_ref: dict[str, list[int]] = defaultdict(list)
    for a_idx, el in enumerate(a_elems):
        if a_idx not in a_used and el.ref:
            a_by_ref[el.ref].append(a_idx)

    for b_idx, el in enumerate(b_elems):
        if b_idx in b_to_a or not el.ref:
            continue
        for a_idx in a_by_ref.get(el.ref, ()):
            if a_idx in a_used:
                continue
            a_el = a_elems[a_idx]
            if el.resource_id and a_el.resource_id and el.resource_id != a_el.resource_id:
                continue
            if el.role != a_el.role and (el.label or a_el.label):
                continue
            b_to_a[b_idx] = (a_idx, "ref")
            a_used.add(a_idx)
            break

    key_seen: dict[str, int] = defaultdict(int)
    modified: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    unchanged_count = 0

    for b_idx, old in enumerate(b_elems):
        if b_idx not in b_to_a:
            stable_key = _stable_element_label(old, b_idx, key_seen)
            item = old.to_dict(b_snap.snapshot_id)
            item["key"] = stable_key
            removed.append(item)
            continue

        a_idx, matched_by = b_to_a[b_idx]
        new = a_elems[a_idx]
        if matched_by == "resource_id":
            base = f"id:{old.resource_id}"
        elif matched_by == "role+text":
            base = f"role_text:{old.role}:{old.label}"
        else:
            base = f"ref:{old.ref}"
        occ = key_seen[base]
        key_seen[base] += 1
        stable_key = base if occ == 0 else f"{base}#{occ}"
        changes: dict[str, dict[str, Any]] = {}
        if old.ref != new.ref:
            changes["ref"] = {"before": old.ref, "after": new.ref}
        if old.role != new.role:
            changes["role"] = {"before": old.role, "after": new.role}
        if old.label != new.label:
            changes["label"] = {"before": old.label, "after": new.label}
        if old.value != new.value:
            changes["value"] = {"before": old.value, "after": new.value}
        if old.resource_id != new.resource_id:
            changes["resource_id"] = {"before": old.resource_id, "after": new.resource_id}
        if old.bounds != new.bounds:
            changes["bounds"] = {"before": list(old.bounds), "after": list(new.bounds)}
        if old.flags != new.flags:
            changes["flags"] = {"before": list(old.flags), "after": list(new.flags)}

        if changes:
            modified.append(
                {
                    "key": stable_key,
                    "matched_by": matched_by,
                    "before": old.to_dict(b_snap.snapshot_id),
                    "after": new.to_dict(a_snap.snapshot_id),
                    "changes": changes,
                }
            )
        else:
            unchanged_count += 1

    added: list[dict[str, Any]] = []
    for a_idx, new in enumerate(a_elems):
        if a_idx in a_used:
            continue
        stable_key = _stable_element_label(new, a_idx, key_seen)
        item = new.to_dict(a_snap.snapshot_id)
        item["key"] = stable_key
        added.append(item)

    app_changed = b_snap.foreground_app != a_snap.foreground_app
    orientation_changed = b_snap.orientation != a_snap.orientation
    changed = bool(added or removed or modified or app_changed or orientation_changed)

    return {
        "before_snapshot_id": b_snap.snapshot_id,
        "after_snapshot_id": a_snap.snapshot_id,
        "before_app": b_snap.foreground_app,
        "after_app": a_snap.foreground_app,
        "app_changed": app_changed,
        "orientation_changed": orientation_changed,
        "changed": changed,
        "added_count": len(added),
        "removed_count": len(removed),
        "changed_count": len(modified),
        "unchanged_count": unchanged_count,
        "counts": {
            "before": len(b_elems),
            "after": len(a_elems),
            "added": len(added),
            "removed": len(removed),
            "changed": len(modified),
            "unchanged": unchanged_count,
        },
        "added": added,
        "removed": removed,
        "modified": modified,
    }


def _evaluate_single_assertion(snap: UISnapshot, idx: int, spec: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise InvalidArgsError(f"Assertion[{idx}] must be an object")

    kind = str(spec.get("type") or spec.get("kind") or spec.get("assertion") or "").strip().lower()
    if kind not in SUPPORTED_ASSERTIONS:
        raise InvalidArgsError(
            f"Unsupported assertion type {kind!r}; expected one of {sorted(SUPPORTED_ASSERTIONS)}"
        )

    if kind in {"text_exists", "text_absent"}:
        raw_text = spec.get("text") if spec.get("text") is not None else spec.get("value", spec.get("expected"))
        if raw_text is None or str(raw_text) == "":
            raise InvalidArgsError(f"Assertion[{idx}] {kind} requires non-empty 'text'")
        text_q = str(raw_text)
        exact = bool(spec.get("exact", False))
        role = str(spec["role"]) if spec.get("role") else None
        res_id = str(spec["resource_id"]) if spec.get("resource_id") else (str(spec["id"]) if spec.get("id") else None)
        interactive_only = bool(spec.get("interactive_only", False))
        matches = snap.find(
            text=text_q,
            exact=exact,
            role=role,
            resource_id=res_id,
            interactive_only=interactive_only,
        )
        if kind == "text_exists":
            passed = len(matches) >= 1
            msg = (
                f"Found {len(matches)} element(s) matching text {text_q!r}"
                if passed
                else f"Expected text {text_q!r} to exist, found 0 matches"
            )
        else:
            passed = len(matches) == 0
            msg = (
                f"Text {text_q!r} is absent"
                if passed
                else f"Expected text {text_q!r} to be absent, found {len(matches)} match(es)"
            )
        return {
            "index": idx,
            "type": kind,
            "passed": passed,
            "message": msg,
            "detail": {
                "text": text_q,
                "exact": exact,
                "matched_count": len(matches),
                "matched_refs": [m.ref for m in matches[:20]],
            },
        }

    if kind == "id_exists":
        raw_rid = spec.get("resource_id") or spec.get("id") or spec.get("value") or spec.get("expected")
        if not raw_rid or not str(raw_rid).strip():
            raise InvalidArgsError(f"Assertion[{idx}] id_exists requires non-empty 'resource_id'")
        rid = str(raw_rid).strip()
        exact = bool(spec.get("exact", False))
        role = str(spec["role"]) if spec.get("role") else None
        text_q = str(spec["text"]) if spec.get("text") is not None else None
        matches = snap.find(resource_id=rid, role=role, text=text_q)
        if exact:
            matches = [m for m in matches if m.resource_id == rid]
        passed = len(matches) >= 1
        msg = (
            f"Found {len(matches)} element(s) with resource_id {rid!r}"
            if passed
            else f"Expected resource_id {rid!r} to exist, found 0 matches"
        )
        return {
            "index": idx,
            "type": kind,
            "passed": passed,
            "message": msg,
            "detail": {
                "resource_id": rid,
                "exact": exact,
                "matched_count": len(matches),
                "matched_refs": [m.ref for m in matches[:20]],
            },
        }

    if kind == "role_count_gte":
        raw_role = spec.get("role") or spec.get("value") or spec.get("target")
        if not raw_role or not str(raw_role).strip():
            raise InvalidArgsError(f"Assertion[{idx}] role_count_gte requires non-empty 'role'")
        role = str(raw_role).strip()
        raw_count = spec.get("count")
        for alias in ("min_count", "gte", "expected"):
            if raw_count is None and alias in spec:
                raw_count = spec[alias]
        if raw_count is None:
            raise InvalidArgsError(f"Assertion[{idx}] role_count_gte requires 'count'")
        try:
            min_count = int(raw_count)
        except (TypeError, ValueError) as exc:
            raise InvalidArgsError(f"Assertion[{idx}] role_count_gte count must be an integer") from exc
        if min_count < 0:
            raise InvalidArgsError(f"Assertion[{idx}] role_count_gte count must be >= 0")
        interactive_only = bool(spec.get("interactive_only", False))
        text_q = str(spec["text"]) if spec.get("text") is not None else None
        matches = snap.find(role=role, text=text_q, interactive_only=interactive_only)
        actual = len(matches)
        passed = actual >= min_count
        msg = (
            f"Role {role!r} count {actual} >= {min_count}"
            if passed
            else f"Expected role {role!r} count >= {min_count}, got {actual}"
        )
        return {
            "index": idx,
            "type": kind,
            "passed": passed,
            "message": msg,
            "detail": {
                "role": role,
                "expected_min": min_count,
                "actual_count": actual,
                "matched_refs": [m.ref for m in matches[:20]],
            },
        }

    if kind == "bounds_within":
        raw_box = spec.get("bounds") or spec.get("box") or spec.get("rect") or spec.get("within")
        if raw_box is not None:
            bx1, by1, bx2, by2 = _coerce_bounds(raw_box)
        else:
            sw, sh = snap.screen_size
            if sw <= 0 or sh <= 0:
                raise InvalidArgsError(
                    f"Assertion[{idx}] bounds_within requires 'bounds' when snapshot screen_size is {snap.screen_size}"
                )
            bx1, by1, bx2, by2 = (0, 0, sw, sh)

        locator = spec.get("locator")
        ref = spec.get("ref")
        text_q = spec.get("text")
        role = spec.get("role")
        res_id = spec.get("resource_id") or spec.get("id")
        has_selector = any(v is not None and v != "" for v in (locator, ref, text_q, role, res_id))

        if locator:
            targets = resolve_locator(snap, str(locator))
        elif ref:
            ref_tok = str(ref).strip()
            if ":" in ref_tok:
                ref_tok = ref_tok.rsplit(":", 1)[-1].strip()
            el = snap.by_ref.get(ref_tok)
            targets = [el] if el is not None else []
        elif has_selector:
            targets = snap.find(
                text=str(text_q) if text_q is not None else None,
                exact=bool(spec.get("exact", False)),
                role=str(role) if role else None,
                resource_id=str(res_id) if res_id else None,
            )
        else:
            targets = list(snap.elements)

        if has_selector and not targets:
            return {
                "index": idx,
                "type": kind,
                "passed": False,
                "message": "No elements matched selector for bounds_within",
                "detail": {
                    "container": [bx1, by1, bx2, by2],
                    "checked_count": 0,
                    "violations": [],
                },
            }

        violations: list[dict[str, Any]] = []
        for el in targets:
            x1, y1, x2, y2 = el.bounds
            if not (bx1 <= x1 and by1 <= y1 and x2 <= bx2 and y2 <= by2):
                violations.append({"ref": el.ref, "role": el.role, "label": el.label, "bounds": list(el.bounds)})

        passed = len(violations) == 0
        msg = (
            f"All {len(targets)} checked element(s) fall within [{bx1},{by1},{bx2},{by2}]"
            if passed
            else f"{len(violations)}/{len(targets)} element(s) exceed bounds [{bx1},{by1},{bx2},{by2}]"
        )
        return {
            "index": idx,
            "type": kind,
            "passed": passed,
            "message": msg,
            "detail": {
                "container": [bx1, by1, bx2, by2],
                "checked_count": len(targets),
                "violations": violations[:20],
            },
        }

    # package_equals
    raw_pkg = spec.get("package")
    for alias in ("app", "expected", "value"):
        if raw_pkg is None and alias in spec:
            raw_pkg = spec[alias]
    if raw_pkg is None or not str(raw_pkg).strip():
        raise InvalidArgsError(f"Assertion[{idx}] package_equals requires non-empty 'package'")
    expected_pkg = str(raw_pkg).strip()
    actual_pkg = snap.foreground_app.strip()
    ignore_case = bool(spec.get("ignore_case", False))
    passed = (actual_pkg.lower() == expected_pkg.lower()) if ignore_case else (actual_pkg == expected_pkg)
    msg = (
        f"Foreground package matches {expected_pkg!r}"
        if passed
        else f"Expected foreground package {expected_pkg!r}, got {actual_pkg!r}"
    )
    return {
        "index": idx,
        "type": kind,
        "passed": passed,
        "message": msg,
        "detail": {
            "expected": expected_pkg,
            "actual": actual_pkg,
        },
    }


def evaluate_ui_assertions(
    snapshot: UISnapshot | dict[str, Any] | str,
    assertions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate a deterministic list of UI assertions against a snapshot."""
    if not isinstance(assertions, list):
        raise InvalidArgsError("assertions must be a list of assertion objects")

    snap = coerce_snapshot(snapshot)
    results = [_evaluate_single_assertion(snap, idx, spec) for idx, spec in enumerate(assertions)]
    passed_count = sum(1 for r in results if r["passed"])
    failed_count = len(results) - passed_count
    return {
        "passed": failed_count == 0,
        "total": len(results),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "snapshot_id": snap.snapshot_id,
        "foreground_app": snap.foreground_app,
        "results": results,
    }
