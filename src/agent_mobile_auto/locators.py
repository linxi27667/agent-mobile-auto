"""Semantic UI locators inspired by ego-lite / Playwright for mobile snapshots.

Supported syntax (all support optional ``>> nth=<index>`` suffix):
- ``role:Button[name="Submit"]``   exact label/value match on role
- ``role:Button[name~="Sub"]``     case-insensitive substring match on role
- ``role:TextField``               match any element with role
- ``text="Wi-Fi"``                 exact label/value match
- ``text~="wi-fi"``                case-insensitive substring match
- ``id:search_bar``                case-insensitive substring/suffix match on resource_id
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent_mobile_auto.errors import ElementNotFoundError, InvalidArgsError
from agent_mobile_auto.snapshot import UIElement, UISnapshot

_NTH_SPLIT_RE = re.compile(r"\s*>>\s*nth\s*=\s*(-?\d+)\s*$", re.IGNORECASE)
_ROLE_RE = re.compile(
    r'^role\s*:\s*([A-Za-z0-9_]+)(?:\[\s*name\s*(~?=)\s*(?:"([^"]*)"|\'([^\']*)\')\s*\])?$',
    re.IGNORECASE,
)
_TEXT_RE = re.compile(r'^text\s*(~?=)\s*(?:"([^"]*)"|\'([^\']*)\')$', re.IGNORECASE)
_ID_RE = re.compile(r"^id\s*:\s*(.+)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SemanticLocator:
    raw: str
    role: str | None = None
    text: str | None = None
    exact: bool = False
    resource_id: str | None = None
    nth: int | None = None


def is_semantic_locator(expr: str) -> bool:
    """Return True if ``expr`` uses semantic locator syntax rather than a scoped ref."""
    s = expr.strip()
    if not s or s.startswith("@"):
        return False
    low = s.lower()
    return (
        low.startswith("role:")
        or low.startswith("text=")
        or low.startswith("text~=")
        or low.startswith("id:")
    )


def parse_locator(expr: str) -> SemanticLocator:
    """Parse a semantic locator expression into a structured ``SemanticLocator``."""
    raw = expr.strip()
    if not raw:
        raise InvalidArgsError("Locator expression must be non-empty")

    nth: int | None = None
    body = raw
    m_nth = _NTH_SPLIT_RE.search(body)
    if m_nth:
        nth = int(m_nth.group(1))
        body = body[: m_nth.start()].strip()

    m_role = _ROLE_RE.match(body)
    if m_role:
        role = m_role.group(1)
        op = m_role.group(2)
        val = m_role.group(3) if m_role.group(3) is not None else m_role.group(4)
        return SemanticLocator(
            raw=raw,
            role=role,
            text=val,
            exact=(op == "=") if op else False,
            nth=nth,
        )

    m_text = _TEXT_RE.match(body)
    if m_text:
        op = m_text.group(1)
        val = m_text.group(2) if m_text.group(2) is not None else m_text.group(3)
        return SemanticLocator(
            raw=raw,
            text=val,
            exact=(op == "="),
            nth=nth,
        )

    m_id = _ID_RE.match(body)
    if m_id:
        rid = m_id.group(1).strip().strip("\"'")
        if not rid:
            raise InvalidArgsError(f"Empty resource_id in locator {expr!r}")
        return SemanticLocator(raw=raw, resource_id=rid, nth=nth)

    raise InvalidArgsError(
        f"Invalid semantic locator {expr!r}; expected role:..., text=..., text~=..., or id:..."
    )


def resolve_locator(snapshot: UISnapshot, expr: str) -> list[UIElement]:
    """Resolve a semantic locator against ``snapshot`` (applying optional ``>> nth=k``)."""
    loc = parse_locator(expr)
    matches = snapshot.find(
        text=loc.text,
        exact=loc.exact,
        role=loc.role,
        resource_id=loc.resource_id,
    )
    if loc.nth is not None:
        if not matches:
            return []
        try:
            return [matches[loc.nth]]
        except IndexError:
            return []
    return matches


def resolve_unique_locator(snapshot: UISnapshot, expr: str) -> UIElement:
    """Resolve a semantic locator to a single target element, preferring interactive matches."""
    matches = resolve_locator(snapshot, expr)
    if not matches:
        raise ElementNotFoundError(
            f"Semantic locator {expr!r} matched 0 elements in snapshot {snapshot.snapshot_id!r} "
            f"(app={snapshot.foreground_app!r})"
        )
    if len(matches) == 1:
        return matches[0]
    interactive = [m for m in matches if m.is_interactive]
    if len(interactive) == 1:
        return interactive[0]
    return interactive[0] if interactive else matches[0]
