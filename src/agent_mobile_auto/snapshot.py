"""Unified Android/iOS UI snapshot parsing, L1/L2 rendering, semantic search, and freshness checks."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agent_mobile_auto.errors import ElementNotFoundError, StaleSnapshotError
from agent_mobile_auto.protocol import ObserveMode, format_scoped_ref

_ANDROID_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_ACTIONABLE_ROLES = frozenset(
    {
        "Button",
        "TextField",
        "SearchField",
        "SecureTextField",
        "Switch",
        "CheckBox",
        "Cell",
        "Tab",
        "Link",
        "Slider",
        "Stepper",
    }
)

_ANDROID_ROLE_MAP = {
    "android.widget.Button": "Button",
    "android.widget.ImageButton": "Button",
    "android.widget.EditText": "TextField",
    "android.widget.AutoCompleteTextView": "TextField",
    "android.widget.Switch": "Switch",
    "androidx.appcompat.widget.SwitchCompat": "Switch",
    "android.widget.CheckBox": "CheckBox",
    "android.widget.RadioButton": "CheckBox",
    "android.widget.TextView": "Text",
    "android.widget.ImageView": "Image",
    "android.widget.SeekBar": "Slider",
    "androidx.recyclerview.widget.RecyclerView": "List",
    "android.widget.ListView": "List",
    "android.widget.ScrollView": "ScrollView",
    "androidx.core.widget.NestedScrollView": "ScrollView",
    "android.webkit.WebView": "WebView",
    "android.widget.FrameLayout": "View",
    "android.widget.LinearLayout": "View",
    "android.widget.RelativeLayout": "View",
    "androidx.constraintlayout.widget.ConstraintLayout": "View",
    "android.view.ViewGroup": "View",
    "android.view.View": "View",
}

_IOS_ROLE_MAP = {
    "XCUIElementTypeButton": "Button",
    "XCUIElementTypeTextField": "TextField",
    "XCUIElementTypeSecureTextField": "SecureTextField",
    "XCUIElementTypeSearchField": "SearchField",
    "XCUIElementTypeSwitch": "Switch",
    "XCUIElementTypeCheckBox": "CheckBox",
    "XCUIElementTypeCell": "Cell",
    "XCUIElementTypeStaticText": "Text",
    "XCUIElementTypeImage": "Image",
    "XCUIElementTypeLink": "Link",
    "XCUIElementTypeSlider": "Slider",
    "XCUIElementTypeStepper": "Stepper",
    "XCUIElementTypeTab": "Tab",
    "XCUIElementTypeTable": "List",
    "XCUIElementTypeCollectionView": "List",
    "XCUIElementTypeScrollView": "ScrollView",
    "XCUIElementTypeWebView": "WebView",
    "XCUIElementTypeOther": "View",
    "XCUIElementTypeWindow": "Window",
    "XCUIElementTypeNavigationBar": "NavBar",
    "XCUIElementTypeApplication": "Application",
}


def _bool_attr(val: str | None, *, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() == "true"


def _int_attr(val: str | None, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(float(val.strip()))
    except (ValueError, TypeError):
        return default


def _normalize_android_role(class_name: str, clickable: bool, editable: bool) -> str:
    if class_name in _ANDROID_ROLE_MAP:
        role = _ANDROID_ROLE_MAP[class_name]
    elif class_name:
        role = class_name.rsplit(".", 1)[-1] or "View"
    else:
        role = "View"
    if editable:
        return "TextField"
    if role == "View" and clickable:
        return "Button"
    return role


def _normalize_ios_role(tag_or_type: str) -> str:
    if tag_or_type in _IOS_ROLE_MAP:
        return _IOS_ROLE_MAP[tag_or_type]
    if tag_or_type.startswith("XCUIElementType"):
        return tag_or_type[len("XCUIElementType") :] or "View"
    return tag_or_type or "View"


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    return " ".join(raw.split())


def _safe_quote(text: str, max_len: int = 80) -> str:
    trimmed = text if len(text) <= max_len else text[: max_len - 1] + "…"
    return trimmed.replace('"', "'")


@dataclass(slots=True)
class UIElement:
    """Normalized UI element extracted from Android or iOS accessibility XML."""

    ref: str
    role: str
    label: str
    resource_id: str
    bounds: tuple[int, int, int, int]
    flags: tuple[str, ...]
    value: str = ""
    semantic_key: tuple[str, str, str, int] = ("", "", "", 0)
    attrs: dict[str, Any] = field(default_factory=dict)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    @property
    def is_interactive(self) -> bool:
        return (
            "clickable" in self.flags
            or "editable" in self.flags
            or self.role in _ACTIONABLE_ROLES
        )

    def to_dict(self, snapshot_id: str = "") -> dict[str, Any]:
        cx, cy = self.center
        out: dict[str, Any] = {
            "ref": self.ref,
            "role": self.role,
            "label": self.label,
            "value": self.value,
            "resource_id": self.resource_id,
            "bounds": list(self.bounds),
            "center": [cx, cy],
            "flags": list(self.flags),
            "interactive": self.is_interactive,
        }
        if snapshot_id:
            out["scoped_ref"] = format_scoped_ref(snapshot_id, self.ref)
        return out

    def format_compact_line(self) -> str:
        flags_str = f" ({', '.join(self.flags)})" if self.flags else ""
        label_part = f' "{_safe_quote(self.label)}"' if self.label else ""
        val_part = ""
        if self.value and self.value != self.label:
            val_part = f' val="{_safe_quote(self.value, max_len=40)}"'
        id_part = ""
        if not self.label and not self.value and self.resource_id:
            short_id = self.resource_id.rsplit("/", 1)[-1]
            id_part = f" id={_safe_quote(short_id, max_len=40)}"
        x1, y1, x2, y2 = self.bounds
        return f"[{self.ref}] {self.role}{label_part}{flags_str}{val_part}{id_part} @[{x1},{y1},{x2},{y2}]"


@dataclass(slots=True)
class UISnapshot:
    """Structured snapshot bound to snapshot_id, generation, and device lease_epoch."""

    device_id: str
    platform: str
    snapshot_id: str
    generation: int
    captured_at: str
    foreground_app: str
    orientation: str
    screen_size: tuple[int, int]
    elements: list[UIElement]
    lease_epoch: int = 0
    raw_xml: str = ""
    by_ref: dict[str, UIElement] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.by_ref and self.elements:
            self.by_ref = {el.ref: el for el in self.elements}

    def find(
        self,
        *,
        text: str | None = None,
        exact: bool = False,
        role: str | None = None,
        resource_id: str | None = None,
        interactive_only: bool = False,
    ) -> list[UIElement]:
        """Search snapshot elements by text/label, role, resource_id, and interactivity."""
        matches: list[UIElement] = []
        role_lc = role.strip().lower() if role else None
        res_lc = resource_id.strip().lower() if resource_id else None
        text_q = text.strip() if text else None

        for el in self.elements:
            if interactive_only and not el.is_interactive:
                continue
            if role_lc and el.role.lower() != role_lc:
                continue
            if res_lc and res_lc not in el.resource_id.lower():
                continue
            if text_q is not None:
                if exact:
                    if el.label != text_q and el.value != text_q:
                        continue
                else:
                    hay = f"{el.label} {el.value}".lower()
                    if text_q.lower() not in hay:
                        continue
            matches.append(el)
        return matches


def _aggregate_descendant_text(node: ET.Element, *, max_parts: int = 3, max_chars: int = 80) -> str:
    """Collect concise visible text from descendant nodes for clickable containers without own label."""
    parts: list[str] = []
    seen: set[str] = set()
    for child in node.iter("node"):
        if child is node:
            continue
        txt = _clean_text(child.attrib.get("text")) or _clean_text(child.attrib.get("content-desc"))
        if not txt or txt in seen:
            continue
        seen.add(txt)
        parts.append(txt)
        if len(parts) >= max_parts:
            break
    joined = " | ".join(parts)
    return joined[:max_chars] if len(joined) > max_chars else joined


def _collect_android_elements(root: ET.Element, *, foreground_app: str = "") -> list[UIElement]:
    out: list[UIElement] = []
    seen_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    filter_systemui = bool(foreground_app) and foreground_app.strip().lower() != "com.android.systemui"

    for node in root.iter("node"):
        attrib = node.attrib
        pkg = attrib.get("package", "").strip()
        clickable = _bool_attr(attrib.get("clickable"))
        long_clickable = _bool_attr(attrib.get("long-clickable"))
        checkable = _bool_attr(attrib.get("checkable"))
        if filter_systemui and pkg == "com.android.systemui" and not (clickable or long_clickable or checkable):
            continue

        m = _ANDROID_BOUNDS_RE.search(attrib.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if x2 <= x1 or y2 <= y1:
            continue

        class_name = attrib.get("class", "")
        text = _clean_text(attrib.get("text"))
        desc = _clean_text(attrib.get("content-desc"))
        label = text or desc
        value = desc if (text and desc and desc != text) else ""
        res_id = attrib.get("resource-id", "").strip()

        enabled = _bool_attr(attrib.get("enabled"), default=True)
        checked = _bool_attr(attrib.get("checked"))
        selected = _bool_attr(attrib.get("selected"))
        scrollable = _bool_attr(attrib.get("scrollable"))
        editable = class_name in {
            "android.widget.EditText",
            "android.widget.AutoCompleteTextView",
        }
        role = _normalize_android_role(class_name, clickable, editable)

        # For clickable containers with no direct text/desc (e.g. list rows / settings cards),
        # aggregate concise child labels so `-i` snapshots remain human & LLM readable.
        if not label and (clickable or long_clickable) and not editable:
            agg = _aggregate_descendant_text(node)
            if agg:
                label = agg

        actionable = clickable or long_clickable or checkable or editable or role in _ACTIONABLE_ROLES
        has_status = bool(label or value or checked or selected)
        if not actionable and not has_status:
            continue
        if scrollable and not clickable and not label and not value:
            continue

        flags: list[str] = ["enabled" if enabled else "disabled"]
        if clickable:
            flags.append("clickable")
        if long_clickable:
            flags.append("long-clickable")
        if editable:
            flags.append("editable")
        if checkable:
            flags.append("checked" if checked else "unchecked")
        elif checked:
            flags.append("checked")
        if selected:
            flags.append("selected")

        base_key = (res_id, role, label)
        occ = seen_counts[base_key]
        seen_counts[base_key] += 1
        out.append(
            UIElement(
                ref="",
                role=role,
                label=label,
                resource_id=res_id,
                bounds=(x1, y1, x2, y2),
                flags=tuple(flags),
                value=value,
                semantic_key=(base_key[0], base_key[1], base_key[2], occ),
                attrs=dict(attrib),
            )
        )
    return out


def _collect_ios_elements(root: ET.Element) -> list[UIElement]:
    out: list[UIElement] = []
    seen_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for node in root.iter():
        tag = node.attrib.get("type") or node.tag
        if not tag.startswith("XCUIElementType"):
            continue
        if tag in ("XCUIElementTypeApplication", "XCUIElementTypeWindow"):
            continue
        attrib = node.attrib
        if "visible" in attrib and not _bool_attr(attrib.get("visible"), default=True):
            continue
        x = _int_attr(attrib.get("x"))
        y = _int_attr(attrib.get("y"))
        w = _int_attr(attrib.get("width"))
        h = _int_attr(attrib.get("height"))
        if w <= 0 or h <= 0:
            continue
        x1, y1, x2, y2 = x, y, x + w, y + h

        role = _normalize_ios_role(tag)
        label = _clean_text(attrib.get("label")) or _clean_text(attrib.get("name"))
        value = _clean_text(attrib.get("value"))
        res_id = _clean_text(attrib.get("name"))
        enabled = _bool_attr(attrib.get("enabled"), default=True)
        accessible = _bool_attr(attrib.get("accessible"), default=False)
        selected = _bool_attr(attrib.get("selected"), default=False)

        clickable = role in {
            "Button",
            "Cell",
            "Switch",
            "CheckBox",
            "Tab",
            "Link",
            "TextField",
            "SearchField",
            "SecureTextField",
        }
        editable = role in {"TextField", "SearchField", "SecureTextField"}
        has_status = bool(label or value or selected)

        if role in {"View", "Image", "List", "ScrollView", "NavBar"} and not accessible and not label and not value:
            continue
        if not clickable and not has_status:
            continue

        flags: list[str] = ["enabled" if enabled else "disabled"]
        if clickable and enabled:
            flags.append("clickable")
        if editable:
            flags.append("editable")
        if selected:
            flags.append("selected")

        base_key = (res_id, role, label)
        occ = seen_counts[base_key]
        seen_counts[base_key] += 1
        out.append(
            UIElement(
                ref="",
                role=role,
                label=label,
                resource_id=res_id,
                bounds=(x1, y1, x2, y2),
                flags=tuple(flags),
                value=value,
                semantic_key=(base_key[0], base_key[1], base_key[2], occ),
                attrs=dict(attrib),
            )
        )
    return out


def parse_ui_xml(
    xml_text: str,
    *,
    platform: str,
    device_id: str,
    snapshot_id: str,
    generation: int,
    foreground_app: str,
    orientation: str = "portrait",
    screen_size: tuple[int, int] = (0, 0),
    lease_epoch: int = 0,
    captured_at: str | None = None,
) -> UISnapshot:
    """Parse Android uiautomator XML or iOS WDA XML into a normalized ``UISnapshot``."""
    if not xml_text or not xml_text.strip():
        raise ValueError("xml_text must not be empty")
    cleaned_xml = _ILLEGAL_XML_CHARS_RE.sub("", xml_text)
    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed UI XML: {exc}") from exc

    norm_platform = platform.strip().lower()
    if norm_platform == "android" or root.tag == "hierarchy":
        raw_elements = _collect_android_elements(root, foreground_app=foreground_app)
    else:
        raw_elements = _collect_ios_elements(root)

    width = max(len(str(len(raw_elements))), 2)
    elements: list[UIElement] = []
    for idx, el in enumerate(raw_elements, 1):
        el.ref = f"e{idx:0{width}d}"
        elements.append(el)

    ts = captured_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return UISnapshot(
        device_id=device_id,
        platform=platform,
        snapshot_id=snapshot_id,
        generation=generation,
        captured_at=ts,
        foreground_app=foreground_app,
        orientation=orientation,
        screen_size=screen_size,
        elements=elements,
        lease_epoch=lease_epoch,
        raw_xml=xml_text,
    )


def render_compact(snapshot: UISnapshot, *, interactive_only: bool = False) -> str:
    """Render L1 compact text representation (~90%+ token reduction vs raw XML)."""
    sw, sh = snapshot.screen_size
    header = (
        f"# device={snapshot.device_id} platform={snapshot.platform} "
        f"snapshot={snapshot.snapshot_id} gen={snapshot.generation} "
        f"captured={snapshot.captured_at} app={snapshot.foreground_app} "
        f"orientation={snapshot.orientation} screen={sw}x{sh}"
    )
    lines = [header]
    for el in snapshot.elements:
        if interactive_only and not el.is_interactive:
            continue
        lines.append(el.format_compact_line())
    return "\n".join(lines)


def render_diff(prev: UISnapshot, curr: UISnapshot) -> str:
    """Render L2 semantic diff between previous and current snapshots."""
    header = (
        f"# diff prev={prev.snapshot_id} snapshot={curr.snapshot_id} "
        f"gen={curr.generation} app={curr.foreground_app}"
    )
    prev_map = {el.semantic_key: el for el in prev.elements}
    curr_map = {el.semantic_key: el for el in curr.elements}

    lines = [header]
    for key, el in curr_map.items():
        old = prev_map.get(key)
        if old is None:
            lines.append(f"+ {el.format_compact_line()}")
        elif (old.ref, old.bounds, old.flags, old.value) != (el.ref, el.bounds, el.flags, el.value):
            if old.ref != el.ref:
                lines.append(f"~ {el.format_compact_line()} (was [{old.ref}])")
            else:
                lines.append(f"~ {el.format_compact_line()}")
    for key, old in prev_map.items():
        if key not in curr_map:
            lines.append(f'- [{old.ref}] {old.role} "{_safe_quote(old.label)}"')

    if len(lines) == 1:
        lines.append("(no UI changes)")
    return "\n".join(lines)


def _contains_point(bounds: tuple[int, int, int, int], x: int, y: int) -> bool:
    return bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]


def verify_element_still_valid(
    expected_snap: UISnapshot,
    live_snap: UISnapshot,
    *,
    ref: str | None = None,
    point: tuple[int, int] | None = None,
    max_center_shift_px: int = 24,
) -> None:
    """Verify foreground app, orientation, element identity, drift, and occlusion before tapping."""
    if (
        expected_snap.foreground_app
        and live_snap.foreground_app
        and expected_snap.foreground_app != live_snap.foreground_app
    ):
        raise StaleSnapshotError(
            f"Foreground app changed from {expected_snap.foreground_app!r} to {live_snap.foreground_app!r}; re-observe before tapping"
        )
    if expected_snap.orientation != live_snap.orientation:
        raise StaleSnapshotError(
            f"Screen orientation changed from {expected_snap.orientation!r} to {live_snap.orientation!r}; re-observe before tapping"
        )

    orig_keys = {el.semantic_key for el in expected_snap.elements}

    if ref is not None:
        orig = expected_snap.by_ref.get(ref)
        if orig is None:
            raise ElementNotFoundError(
                f"Element ref {ref!r} not found in snapshot {expected_snap.snapshot_id!r}"
            )
        live_target = live_snap.by_ref.get(ref)
        if live_target is None or live_target.semantic_key != orig.semantic_key:
            # Allow index shift caused by unrelated nodes (e.g. banners/notifications)
            # as long as the exact semantic_key still resolves uniquely and stays within bounds.
            candidates = [el for el in live_snap.elements if el.semantic_key == orig.semantic_key]
            live_target = candidates[0] if len(candidates) == 1 else None
        if live_target is None:
            raise StaleSnapshotError(
                f"Target element [{ref}] ({orig.role} {orig.label!r}) changed or disappeared; re-observe before tapping"
            )
        ocx, ocy = orig.center
        lcx, lcy = live_target.center
        if abs(lcx - ocx) > max_center_shift_px or abs(lcy - ocy) > max_center_shift_px:
            raise StaleSnapshotError(
                f"Target element [{ref}] shifted from {(ocx, ocy)} to {(lcx, lcy)}; re-observe before tapping"
            )
        if "disabled" in live_target.flags and "disabled" not in orig.flags:
            raise StaleSnapshotError(f"Target element [{ref}] became disabled; re-observe before tapping")

        live_idx = next(
            (i for i, item in enumerate(live_snap.elements) if item.ref == live_target.ref),
            len(live_snap.elements),
        )
        for later in live_snap.elements[live_idx + 1 :]:
            if later.semantic_key not in orig_keys and _contains_point(later.bounds, ocx, ocy):
                raise StaleSnapshotError(
                    f"Target element [{ref}] is occluded by new overlay [{later.ref}] ({later.role} {later.label!r}); re-observe before tapping"
                )
        return

    if point is not None:
        px, py = point
        for el in live_snap.elements:
            if el.semantic_key not in orig_keys and _contains_point(el.bounds, px, py):
                raise StaleSnapshotError(
                    f"Tap coordinate ({px}, {py}) covered by new element [{el.ref}] ({el.role} {el.label!r}); re-observe before tapping"
                )
        orig_covering = [e.semantic_key for e in expected_snap.elements if _contains_point(e.bounds, px, py)]
        live_covering = [e.semantic_key for e in live_snap.elements if _contains_point(e.bounds, px, py)]
        orig_top = orig_covering[-1] if orig_covering else None
        live_top = live_covering[-1] if live_covering else None
        if orig_top != live_top:
            raise StaleSnapshotError(
                f"Topmost element at ({px}, {py}) changed; re-observe before tapping"
            )


class SnapshotTracker:
    """Tracks snapshot history, generation increments, epoch binding, and persistence."""

    def __init__(self, *, device_id: str, platform: str) -> None:
        self.device_id = device_id
        self.platform = platform
        self.generation: int = 0
        self._seq: int = 0
        self.previous: UISnapshot | None = None
        self.latest: UISnapshot | None = None

    def bump_generation(self, reason: str = "") -> int:
        _ = reason
        self.generation += 1
        return self.generation

    def capture(
        self,
        xml_text: str,
        *,
        foreground_app: str,
        orientation: str = "portrait",
        screen_size: tuple[int, int] = (0, 0),
        lease_epoch: int = 0,
        mode: ObserveMode = "compact",
        interactive_only: bool = False,
    ) -> tuple[UISnapshot, str]:
        self._seq += 1
        if self.latest is None:
            self.generation = max(1, self.generation)
        elif (
            self.latest.foreground_app != foreground_app
            or self.latest.orientation != orientation
            or self.latest.lease_epoch != lease_epoch
        ):
            self.generation += 1

        snapshot_id = f"snap-{self.generation}-{self._seq:04d}"
        snap = parse_ui_xml(
            xml_text,
            platform=self.platform,
            device_id=self.device_id,
            snapshot_id=snapshot_id,
            generation=self.generation,
            foreground_app=foreground_app,
            orientation=orientation,
            screen_size=screen_size,
            lease_epoch=lease_epoch,
        )
        self.previous = self.latest
        self.latest = snap

        if mode == "full":
            return snap, xml_text
        if (
            mode == "diff"
            and self.previous is not None
            and self.previous.generation == snap.generation
            and self.previous.lease_epoch == snap.lease_epoch
            and self.previous.foreground_app == snap.foreground_app
            and self.previous.orientation == snap.orientation
        ):
            return snap, render_diff(self.previous, snap)
        return snap, render_compact(snap, interactive_only=interactive_only)

    def validate_snapshot(
        self,
        snapshot_id: str,
        *,
        expected_platform: str | None = None,
        expected_device_id: str | None = None,
        expected_lease_epoch: int | None = None,
    ) -> UISnapshot:
        if expected_platform is not None and self.platform.strip().lower() != expected_platform.strip().lower():
            raise StaleSnapshotError(
                f"Snapshot tracker belongs to platform {self.platform!r}, expected {expected_platform!r}"
            )
        if expected_device_id is not None and self.device_id.strip() != expected_device_id.strip():
            raise StaleSnapshotError(
                f"Snapshot tracker belongs to device {self.device_id!r}, expected {expected_device_id!r}"
            )
        if self.latest is None:
            raise StaleSnapshotError(
                f"No active snapshot captured yet (requested {snapshot_id!r}); call observe() first"
            )
        if (
            expected_platform is not None
            and self.latest.platform.strip().lower() != expected_platform.strip().lower()
        ) or (
            expected_device_id is not None
            and self.latest.device_id.strip() != expected_device_id.strip()
        ):
            raise StaleSnapshotError(
                f"Snapshot {snapshot_id!r} belongs to {self.latest.platform}:{self.latest.device_id}, "
                f"expected {expected_platform}:{expected_device_id}"
            )
        if (
            not snapshot_id
            or snapshot_id != self.latest.snapshot_id
            or self.latest.generation != self.generation
        ):
            raise StaleSnapshotError(
                f"Snapshot {snapshot_id!r} is stale; latest is {self.latest.snapshot_id!r} (gen={self.generation})"
            )
        if expected_lease_epoch is not None and self.latest.lease_epoch != expected_lease_epoch:
            raise StaleSnapshotError(
                f"Snapshot {snapshot_id!r} captured at lease epoch {self.latest.lease_epoch} is invalid "
                f"(current epoch={expected_lease_epoch}); re-observe required"
            )
        return self.latest

    def to_state_dict(self) -> dict[str, Any]:
        if self.latest is None:
            return {
                "device_id": self.device_id,
                "platform": self.platform,
                "generation": self.generation,
                "seq": self._seq,
                "latest": None,
            }
        return {
            "device_id": self.device_id,
            "platform": self.platform,
            "generation": self.generation,
            "seq": self._seq,
            "latest": {
                "snapshot_id": self.latest.snapshot_id,
                "generation": self.latest.generation,
                "lease_epoch": self.latest.lease_epoch,
                "captured_at": self.latest.captured_at,
                "foreground_app": self.latest.foreground_app,
                "orientation": self.latest.orientation,
                "screen_size": list(self.latest.screen_size),
                "elements": [
                    {
                        "ref": el.ref,
                        "role": el.role,
                        "label": el.label,
                        "resource_id": el.resource_id,
                        "bounds": list(el.bounds),
                        "flags": list(el.flags),
                        "value": el.value,
                        "semantic_key": list(el.semantic_key),
                    }
                    for el in self.latest.elements
                ],
            },
        }

    @classmethod
    def from_state_dict(cls, data: dict[str, Any]) -> SnapshotTracker:
        tracker = cls(
            device_id=str(data["device_id"]),
            platform=str(data["platform"]),
        )
        tracker.generation = int(data.get("generation", 0))
        tracker._seq = int(data.get("seq", 0))
        latest_data = data.get("latest")
        if isinstance(latest_data, dict):
            seen_counts: dict[tuple[str, str, str], int] = defaultdict(int)
            elements: list[UIElement] = []
            for item in latest_data.get("elements", []):
                role = str(item["role"])
                label = str(item.get("label", ""))
                res_id = str(item.get("resource_id", ""))
                raw_sk = item.get("semantic_key")
                if isinstance(raw_sk, (list, tuple)) and len(raw_sk) == 4:
                    sk = (str(raw_sk[0]), str(raw_sk[1]), str(raw_sk[2]), int(raw_sk[3]))
                else:
                    base_key = (res_id, role, label)
                    occ = seen_counts[base_key]
                    seen_counts[base_key] += 1
                    sk = (res_id, role, label, occ)
                elements.append(
                    UIElement(
                        ref=str(item["ref"]),
                        role=role,
                        label=label,
                        resource_id=res_id,
                        bounds=tuple(int(v) for v in item["bounds"]),  # type: ignore[arg-type]
                        flags=tuple(str(f) for f in item.get("flags", [])),
                        value=str(item.get("value", "")),
                        semantic_key=sk,
                    )
                )
            sz = latest_data.get("screen_size", [0, 0])
            tracker.latest = UISnapshot(
                device_id=tracker.device_id,
                platform=tracker.platform,
                snapshot_id=str(latest_data["snapshot_id"]),
                generation=int(latest_data.get("generation", tracker.generation)),
                lease_epoch=int(latest_data.get("lease_epoch", 0)),
                captured_at=str(latest_data.get("captured_at", "")),
                foreground_app=str(latest_data.get("foreground_app", "")),
                orientation=str(latest_data.get("orientation", "portrait")),
                screen_size=(int(sz[0]), int(sz[1])),
                elements=elements,
                raw_xml="",
            )
        return tracker
