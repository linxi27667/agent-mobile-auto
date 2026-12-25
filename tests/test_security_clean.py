"""Repository hygiene and zero-leakage test for public release readiness."""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build"}
_TEXT_EXTS = {
    ".py",
    ".md",
    ".toml",
    ".yml",
    ".yaml",
    ".json",
    ".txt",
    ".cfg",
    ".ini",
}


def _forbidden_literals() -> list[tuple[str, bool]]:
    """Return ``(pattern, case_sensitive)`` pairs built dynamically so this file never self-matches."""
    return [
        ("高" + "昌", False),
        ("gao" + "chang", False),
        ("Gc" + "_", True),
        ("GcCar" + "Lifts", False),
        ("Gc" + "Work", False),
        ("gk" + "mobile", False),
        ("gc" + "mobile", False),
        ("ume" + "trip", False),
        ("key" + "box", False),
        ("Kernel" + "SU", False),
        ("Kernel" + "Patch", False),
        ("corp" + ".", False),
        ("Gk" + "Desktop", False),
        ("juncheng" + ".liu", False),
        ("308" + "17", True),
        ("C:\\" + "Users\\", False),
        ("D:\\" + "项目\\", False),
        ("C:\\" + "LinxiProjects\\", False),
        ("C:\\" + "Gk" + "Desktop\\", False),
        ("sk-" + "ant-", True),
        ("ghp" + "_", True),
        ("github_" + "pat_", True),
        ("AKIA" + "IOSFODNN", True),
        ("BEGIN " + "PRIVATE KEY", True),
        ("BEGIN RSA " + "PRIVATE KEY", True),
        ("BEGIN OPENSSH " + "PRIVATE KEY", True),
    ]


def _iter_repo_text_files() -> list[Path]:
    files: list[Path] = []
    for p in _REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() in _TEXT_EXTS or p.name in {"LICENSE"}:
            files.append(p)
    return sorted(files)


def test_repo_contains_no_secrets_company_names_or_local_paths() -> None:
    patterns = _forbidden_literals()
    hits: list[str] = []

    for path in _iter_repo_text_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        text_lower = text.lower()
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for pat, case_sensitive in patterns:
            matched = (pat in text) if case_sensitive else (pat.lower() in text_lower)
            if matched:
                hits.append(f"{rel}: matched forbidden token {pat!r}")

    assert not hits, "Forbidden leakage detected:\n" + "\n".join(hits)
