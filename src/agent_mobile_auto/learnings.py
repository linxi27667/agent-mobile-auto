"""Structured per-app learnings store (ego-lite pattern for mobile apps)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent_mobile_auto.paths import default_data_dir

_SAFE_APP_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


@dataclass(slots=True)
class AppLearning:
    """Reusable operational profile and hints for a mobile app package / bundle ID."""

    app_id: str
    platform: str = "android"
    name: str = ""
    accessibility_shielded: bool = False
    prefer_adb_input: bool = False
    prefer_adb_screenshot: bool = False
    prefer_clipboard_input: bool = False
    prefer_native_set_text: bool = False
    notes: list[str] = field(default_factory=list)
    locators: dict[str, str] = field(default_factory=dict)
    relative_regions: dict[str, list[float]] = field(default_factory=dict)
    deep_links: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppLearning:
        return cls(
            app_id=str(data["app_id"]),
            platform=str(data.get("platform", "android")),
            name=str(data.get("name", "")),
            accessibility_shielded=bool(data.get("accessibility_shielded", False)),
            prefer_adb_input=bool(data.get("prefer_adb_input", False)),
            prefer_adb_screenshot=bool(data.get("prefer_adb_screenshot", False)),
            prefer_clipboard_input=bool(data.get("prefer_clipboard_input", False)),
            prefer_native_set_text=bool(data.get("prefer_native_set_text", False)),
            notes=[str(n) for n in data.get("notes", [])],
            locators={str(k): str(v) for k, v in (data.get("locators") or {}).items()},
            relative_regions={
                str(k): [float(x) for x in v]
                for k, v in (data.get("relative_regions") or {}).items()
                if isinstance(v, list) and len(v) == 2
            },
            deep_links={str(k): str(v) for k, v in (data.get("deep_links") or {}).items()},
        )


def _builtin_learnings_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "learnings"


def user_learnings_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override)
    env = os.environ.get("AGENT_MOBILE_LEARNINGS_DIR", "").strip()
    if env:
        return Path(env)
    return default_data_dir() / "learnings"


def _search_dirs(custom_dir: Path | str | None = None) -> list[Path]:
    dirs: list[Path] = []
    u_dir = user_learnings_dir(custom_dir)
    if u_dir.is_dir():
        dirs.append(u_dir)
    b_dir = _builtin_learnings_dir()
    if b_dir.is_dir() and b_dir not in dirs:
        dirs.append(b_dir)
    return dirs


def load_app_learning(app_id: str, *, learnings_dir: Path | str | None = None) -> AppLearning | None:
    """Load structured learning profile for ``app_id`` (user dir overrides built-in dir)."""
    clean = app_id.strip()
    if not clean:
        return None
    safe = _SAFE_APP_RE.sub("_", clean)
    for directory in _search_dirs(learnings_dir):
        cand = directory / f"{safe}.json"
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("app_id"):
                    return AppLearning.from_dict(data)
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                continue
    return None


def list_app_learnings(*, learnings_dir: Path | str | None = None) -> list[AppLearning]:
    """List all available app learnings (user overrides merged over built-ins)."""
    merged: dict[str, AppLearning] = {}
    for directory in reversed(_search_dirs(learnings_dir)):
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("app_id"):
                    item = AppLearning.from_dict(data)
                    merged[item.app_id] = item
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                continue
    return [merged[k] for k in sorted(merged)]


def save_app_learning(
    learning: AppLearning,
    *,
    learnings_dir: Path | str | None = None,
) -> Path:
    """Persist an ``AppLearning`` JSON file into the user learnings directory."""
    target_dir = user_learnings_dir(learnings_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe = _SAFE_APP_RE.sub("_", learning.app_id.strip())
    path = target_dir / f"{safe}.json"
    path.write_text(
        json.dumps(learning.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path
