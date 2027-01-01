"""Generic mobile automation reliability & safety guardrails (v0.6.0).

Pure, offline-testable primitives distilled from real-device mobile automation:
1. Human-in-the-loop preemption & last-millisecond touch/unlock yield guard
2. Incoming notification banner wait/backoff before reading/verifying active screen title
3. Short-query search focus & collision guard (OCR-aware, zero-ambiguity matching)
4. Generic app-send / share-sheet exit verification state machine & fsynced PhaseJournal
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_mobile_auto.errors import (
    ErrorCode,
    InvalidArgsError,
    PreemptionError,
    SearchVerificationError,
)
from agent_mobile_auto.paths import default_data_dir

DEFAULT_IDLE_SECONDS = 8.0
DEFAULT_MIN_OCR_SCORE = 0.8
DEFAULT_RESULT_OCR_SCORE = 0.9
SHORT_QUERY_MIN_LEN = 4
SHORT_QUERY_MAX_LEN = 10
MAX_TARGET_UNREADABLE = 2
MIN_NO_ELLIPSIS_WIDTH = 22
DEFAULT_ABANDON_TIMEOUT_S = 15.0

ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
JOURNAL_EVENTS = frozenset({"started", "filled", "cleared", "submit_intent", "submitted", "finished"})

SEARCH_FAILURE_CODES = frozenset({"entry", "focus", "input", "echo", "empty", "no_match", "title"})

DEFAULT_SECTION_HEADERS = frozenset(
    {
        "功能",
        "联系人",
        "群聊",
        "最常使用",
        "最近使用",
        "应用提醒",
        "聊天记录",
        "搜索网络结果",
        "小程序",
        "公众号",
        "服务号",
        "朋友圈",
        "文章",
        "邮件",
        "文档",
        "日程",
        "微盘",
        "收藏",
        "面聊",
        "工作台",
        "Contacts",
        "Groups",
        "Group Chats",
        "Features",
        "Chat History",
        "Top Hits",
    }
)

DEFAULT_RISK_RE = re.compile(
    r"操作(过于|太)?频繁|安全验证|身份验证|环境异常|[帐账]号(存在)?(异常|风险)"
    r"|登录已?(失效|过期)|重新登录|已在其他设备登录|下线通知|功能被限制|限制使用|拖动滑块"
)
DEFAULT_RISK_BUTTONS = frozenset(
    {
        "确定",
        "知道了",
        "我知道了",
        "去验证",
        "开始验证",
        "重新登录",
        "登录",
        "立即验证",
        "继续",
        "下一步",
        "好的",
        "返回登录",
    }
)

DEFAULT_SHARE_PICKER_TITLES = frozenset({"选择聊天", "选择联系人", "Select Chat", "Select Contact"})
DEFAULT_MAYBE_SENT_PREFIXES = ("已发送", "留在微信", "留在企业微信", "Sent")

_COUNT_RE = re.compile(r"\(\d{1,4}人?\)$")
_BESIDE_COUNT_RE = re.compile(r"\(\d{1,4}人?\)?|\d{1,4}人?\)")
_CUT_RE = re.compile(r"\.{2,}|\u22ef|\u00b7{2,}|\u3002{2,}")
_END_CUT_RE = re.compile(r"(?:\.{2,}|\u22ef+|\u00b7{2,}|\u3002{2,})$")
_DOT_CUT_CHARS = frozenset(".\u2026\u22ef\u00b7\u3002")
_MISREAD_CUT_CHARS = _DOT_CUT_CHARS | frozenset(":_-,、'")
_SEGMENT_RE = re.compile(r"[^\W_]+")
_DATE_RE = re.compile(r"\d{4}|\d[年月日号]")


@dataclass(frozen=True)
class ScreenLine:
    """One recognized screen/OCR line with normalized center coordinates in [0.0, 1.0]."""

    text: str
    score: float
    x: float
    y: float

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScreenLine:
        return cls(
            text=str(data.get("text", "")),
            score=float(data.get("score", 1.0)),
            x=float(data.get("x", 0.5)),
            y=float(data.get("y", 0.5)),
        )


def normalize_ui_text(text: str) -> str:
    """NFKC-normalize text and collapse all whitespace."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def strip_member_count(text: str) -> str:
    """Strip a trailing group member count like ``(12)`` or ``(12人)``."""
    return _COUNT_RE.sub("", normalize_ui_text(text))


def _is_symbol(char: str) -> bool:
    return unicodedata.category(char) in {"So", "Sk", "Cn", "Co", "Cs"} or char in "\u200d\ufe0e\ufe0f\u20e3"


def readable_part(name: str) -> str:
    """Strip emoji/symbols that OCR engines cannot reliably read or type into search."""
    return "".join(c for c in name if not _is_symbol(c)).strip()


def alnum_core(text: str) -> str:
    """Extract alphanumeric/CJK core characters from normalized UI text."""
    return "".join(c for c in normalize_ui_text(text) if c.isalnum())


def _build_rival_forms(rivals: Iterable[str]) -> tuple[str, ...]:
    forms: dict[str, None] = {}
    for rival in rivals:
        norm = normalize_ui_text(rival)
        if norm:
            forms[norm] = None
        readable = readable_part(rival)
        if readable != rival.strip():
            alt = normalize_ui_text(readable)
            if alt:
                forms[alt] = None
    return tuple(forms)


class TargetSpec(str):
    """Expected screen target name plus rival/OCR constraints for collision-free verification."""

    is_group: bool
    by_core: bool
    rivals: tuple[str, ...]
    rivals_complete: bool
    unreadable: frozenset[str]
    rival_forms: tuple[str, ...]

    def __new__(
        cls,
        name: str,
        *,
        is_group: bool = False,
        readable_unique: bool = False,
        rivals: Iterable[str] = (),
        rivals_complete: bool = False,
        unreadable: Iterable[str] = (),
        _rival_forms: tuple[str, ...] | None = None,
    ) -> TargetSpec:
        self = super().__new__(cls, name)
        self.is_group = bool(is_group)
        self.by_core = (
            bool(readable_unique)
            and readable_part(name) != name.strip()
            and len(alnum_core(name)) >= 2
        )
        self.rivals = tuple(rivals)
        self.rivals_complete = bool(rivals_complete)
        self.unreadable = frozenset(
            c for ch in unreadable for c in normalize_ui_text(ch) if not _is_symbol(c)
        )
        if _rival_forms is not None:
            self.rival_forms = _rival_forms
        elif self.rivals_complete and self.rivals:
            self.rival_forms = _build_rival_forms(self.rivals)
        else:
            self.rival_forms = ()
        return self

    def with_unreadable(self, unreadable: Iterable[str]) -> TargetSpec:
        clone = TargetSpec(
            str(self),
            is_group=self.is_group,
            rivals=self.rivals,
            rivals_complete=self.rivals_complete,
            unreadable=unreadable,
            _rival_forms=self.rival_forms,
        )
        clone.by_core = self.by_core
        return clone

    def without_relax(self) -> TargetSpec:
        clone = TargetSpec(
            str(self),
            is_group=self.is_group,
            rivals=self.rivals,
            rivals_complete=False,
            unreadable=(),
            _rival_forms=(),
        )
        clone.by_core = self.by_core
        return clone


# ---------------------------------------------------------------------------
# 1. Human-in-the-loop preemption & last-millisecond touch/unlock yield guard
# ---------------------------------------------------------------------------


def wait_until_device_idle(
    probe: Any,
    wait_ms: int,
    *,
    idle_seconds: float = DEFAULT_IDLE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    poll_interval_s: float = 1.0,
) -> None:
    """Wait until no human is interacting and no call is active before automation begins.

    Even when the screen is awake on the lockscreen, a human may be entering a PIN or reading
    notifications, so we require either screen-off or ``idle_seconds`` of inactivity.
    """
    deadline = clock() + max(0, int(wait_ms)) / 1000.0
    while True:
        call = bool(probe.in_call())
        if not call and (not probe.awake() or float(probe.idle_seconds()) >= idle_seconds):
            return
        if clock() >= deadline:
            if call:
                raise PreemptionError("Active voice/video call detected", code=ErrorCode.IN_CALL)
            raise PreemptionError(
                "Timed out waiting for live user to become idle",
                code=ErrorCode.USER_BUSY_TIMEOUT,
            )
        probe.wait(poll_interval_s)


class InteractionGuard:
    """Re-verified before every mutating action; immediately yields on physical human touch."""

    def __init__(
        self,
        probe: Any,
        deadline: float,
        *,
        not_after: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.probe = probe
        self.deadline = float(deadline)
        self.not_after = not_after
        self.clock = clock
        self.wall_clock = wall_clock
        self.baseline = int(probe.touch_count())

    def assert_untouched(self) -> None:
        """Zero-roundtrip last-millisecond check right before tapping or injecting input."""
        if int(self.probe.touch_count()) != self.baseline:
            raise PreemptionError(
                "Physical touch detected from live user; yielding control immediately",
                code=ErrorCode.USER_TOUCH_ABORT,
            )

    def check(self, expected_app: str | None = None, *, timed: bool = True) -> tuple[str, str]:
        """Verify untouched, not in call, within operation deadline, and expected foreground app."""
        self.assert_untouched()
        if self.probe.in_call():
            raise PreemptionError("Active call started during automation", code=ErrorCode.IN_CALL)
        if timed and self.clock() > self.deadline:
            raise PreemptionError(
                "Operation deadline exceeded",
                code=ErrorCode.TIMEOUT,
                exit_code=1,
            )
        focus = self.probe.focus()
        if expected_app and focus[0] != expected_app:
            raise PreemptionError(
                f"Foreground app changed from {expected_app!r} to {focus[0]!r}",
                code=ErrorCode.FOREGROUND_CHANGED,
                exit_code=1,
            )
        return focus

    def before_commit(self, expected_app: str | None = None) -> tuple[str, str]:
        """Full pre-commit gate: authorization expiry, optional device identity, and live guard."""
        if self.not_after is not None and self.wall_clock() > self.not_after:
            raise PreemptionError(
                "Scheduled authorization window expired before commit",
                code=ErrorCode.SEND_WINDOW_EXPIRED,
                exit_code=1,
            )
        confirm_fn = getattr(self.probe, "confirm_identity", None)
        if callable(confirm_fn):
            confirm_fn()
        return self.check(expected_app)

    def guarded_tap(self, x: float, y: float, expected_app: str | None = None) -> None:
        self.check(expected_app)
        self.probe.tap(x, y)

    def wait_focus(self, fragment: str, seconds: float, *, poll_s: float = 0.15) -> bool:
        end = self.clock() + max(0.0, float(seconds))
        while True:
            if fragment in "/".join(self.check()):
                return True
            if self.clock() >= end:
                return False
            self.probe.wait(poll_s)


def detect_numeric_keypad(lines: Sequence[ScreenLine]) -> dict[str, tuple[float, float]] | None:
    """Derive 0-9 keypad centers from recognized digits on screen with strict grid checks."""
    seen: dict[str, tuple[float, float]] = {}
    for line in lines:
        text = normalize_ui_text(line.text)
        if re.fullmatch(r"[1-9]", text):
            if text in seen:
                return None
            seen[text] = (line.x, line.y)
    if not all(d in seen for d in "24578"):
        return None
    x, y = seen["5"]
    dx, dy = x - seen["4"][0], y - seen["2"][1]
    if (
        dx <= 0.1
        or dy <= 0.05
        or abs(seen["8"][1] - y - dy) > 0.02
        or abs(seen["7"][0] - seen["4"][0]) > 0.03
    ):
        return None
    keys = {
        str(i): (x + dx * ((i - 1) % 3 - 1), y + dy * ((i - 1) // 3 - 1))
        for i in range(1, 10)
    }
    keys["0"] = (x, y + 2 * dy)
    return keys


def guarded_unlock_yield(
    probe: Any,
    guard: InteractionGuard,
    *,
    read_lines: Callable[[float, float], Sequence[ScreenLine]],
    enter_digits: Callable[[dict[str, tuple[float, float]]], None],
    wake_and_dismiss: Callable[[], None],
    is_device_secured: Callable[[], bool] | None = None,
    pin_entry_labels: Sequence[str] = ("输入密码", "Enter password", "Use PIN"),
    before_entry: Callable[[], None] | None = None,
    max_drift: float = 0.02,
) -> bool:
    """Human-first unlock yield guard: never fight or relock when a live user takes over.

    Returns True when ``enter_digits`` ran and unlocked the device, False when the screen was
    only dimmed (not secured), and raises ``PreemptionError(USER_TOUCH_ABORT)`` whenever the
    owner touches or unlocks the phone before any digit is entered.
    """
    # Pre-warm screen reader while dark so keypad does not auto-collapse during cold start.
    try:
        read_lines(0.3, 0.95)
    except Exception:
        pass
    guard.assert_untouched()
    if not probe.locked():
        raise PreemptionError("Device already unlocked by user", code=ErrorCode.USER_TOUCH_ABORT)

    secured = bool(is_device_secured()) if callable(is_device_secured) else True
    wake_and_dismiss()
    guard.assert_untouched()
    if not probe.locked():
        if secured:
            raise PreemptionError(
                "Secured device unlocked by live user during wake",
                code=ErrorCode.USER_TOUCH_ABORT,
            )
        return False

    lines = list(read_lines(0.3, 0.95))
    normalized_labels = {normalize_ui_text(lbl) for lbl in pin_entry_labels}
    entry = [ln for ln in lines if normalize_ui_text(ln.text) in normalized_labels]
    if len(entry) == 1:
        guard.assert_untouched()
        if not probe.locked():
            raise PreemptionError(
                "Device unlocked by live user before PIN entry tap",
                code=ErrorCode.USER_TOUCH_ABORT,
            )
        probe.tap(entry[0].x, entry[0].y)
        probe.wait(1.0)
        lines = list(read_lines(0.3, 0.95))

    keys = detect_numeric_keypad(lines)
    if keys is None:
        guard.assert_untouched()
        if not probe.locked():
            raise PreemptionError(
                "Keypad disappeared because user unlocked the device",
                code=ErrorCode.USER_TOUCH_ABORT,
            )
        raise PreemptionError("Unlock keypad not detected", code=ErrorCode.BACKEND_ERROR, exit_code=1)

    # Confirm keypad geometry is stable across two consecutive reads before tapping any digit.
    again = detect_numeric_keypad(read_lines(0.3, 0.95))
    if again is None or any(
        abs(again[d][0] - keys[d][0]) > max_drift or abs(again[d][1] - keys[d][1]) > max_drift
        for d in keys
    ):
        guard.assert_untouched()
        if not probe.locked():
            raise PreemptionError(
                "User unlocked device during keypad stability check",
                code=ErrorCode.USER_TOUCH_ABORT,
            )
        raise PreemptionError("Unlock keypad shifted or collapsed", code=ErrorCode.BACKEND_ERROR, exit_code=1)

    # Last-millisecond re-checks right after OCR latency and right before entering digits.
    if callable(before_entry):
        before_entry()
    if not probe.locked():
        raise PreemptionError(
            "User unlocked device right before PIN entry",
            code=ErrorCode.USER_TOUCH_ABORT,
        )
    guard.assert_untouched()
    enter_digits(keys)
    return True


# ---------------------------------------------------------------------------
# 2. Incoming notification banner wait/backoff guard
# ---------------------------------------------------------------------------


def wait_past_notification_banner(
    read_lines: Callable[[], Sequence[ScreenLine]],
    predicate: Callable[[Sequence[ScreenLine]], bool],
    *,
    guard: InteractionGuard | None = None,
    expected_app: str | None = None,
    max_attempts: int = 4,
    backoff_s: float = 1.2,
    wait_fn: Callable[[float], None] | None = None,
    timed: bool = True,
    abort_predicate: Callable[[Sequence[ScreenLine]], bool] | None = None,
) -> tuple[bool, list[ScreenLine]]:
    """Wait passively when a heads-up notification banner obscures the active screen title.

    Touches nothing while waiting; returns ``(matched, last_lines)``. Exits early if
    ``abort_predicate(lines)`` returns True (e.g., modal risk/security prompt appeared).
    """
    sleeper = wait_fn or (guard.probe.wait if guard is not None else time.sleep)
    lines: list[ScreenLine] = []
    for attempt in range(max(1, int(max_attempts))):
        if attempt > 0:
            sleeper(backoff_s)
        if guard is not None:
            guard.check(expected_app, timed=timed)
        lines = list(read_lines())
        if abort_predicate is not None and abort_predicate(lines):
            return False, lines
        if predicate(lines):
            return True, lines
    return False, lines


def wait_top_header_visible(
    read_top_lines: Callable[[], Sequence[ScreenLine]],
    header_word: str,
    *,
    guard: InteractionGuard | None = None,
    expected_app: str | None = None,
    max_attempts: int = 8,
    backoff_s: float = 0.7,
    wait_fn: Callable[[float], None] | None = None,
) -> tuple[bool, tuple[float, float] | None]:
    """Wait until the top navigation bar title is unobstructed (returns optional search icon pos)."""
    sleeper = wait_fn or (guard.probe.wait if guard is not None else time.sleep)
    pattern = re.compile(rf"^{re.escape(normalize_ui_text(header_word))}(\(\d+\+?\))?$")
    for attempt in range(max(1, int(max_attempts))):
        if attempt > 0:
            sleeper(backoff_s)
        if guard is not None:
            guard.check(expected_app)
        lines = list(read_top_lines())
        titles = [
            ln
            for ln in lines
            if 0.06 < ln.y < 0.095 and 0.35 < ln.x < 0.65 and pattern.match(normalize_ui_text(ln.text))
        ]
        if titles:
            icons = [
                ln
                for ln in lines
                if ln.x > titles[0].x + 0.1
                and abs(ln.y - titles[0].y) < 0.015
                and normalize_ui_text(ln.text) in {"Q", "O", "Q、"}
            ]
            return True, ((icons[0].x, icons[0].y) if icons else None)
    return False, None


# ---------------------------------------------------------------------------
# 3. Short-query search focus & collision guard
# ---------------------------------------------------------------------------


def _cut_short(text: str) -> bool:
    return bool(_CUT_RE.search(normalize_ui_text(text)))


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in text)


def _chars_compatible(
    seen: str,
    candidate: str,
    unreadable: frozenset[str],
    *,
    prefix: bool = False,
    wildcard_symbols: bool = False,
) -> bool:
    target_len = len(seen)
    positions = {0}
    for char in candidate:
        if prefix and target_len in positions:
            return True
        if char in unreadable or (wildcard_symbols and _is_symbol(char)):
            positions = positions | {pos + 1 for pos in positions if pos < target_len}
        else:
            positions = {pos + 1 for pos in positions if pos < target_len and seen[pos] == char}
        if not positions:
            return False
    return target_len in positions


def _prefix_end_indices(seen: str, want: str, unreadable: frozenset[str]) -> list[int]:
    target_len = len(seen)
    positions = {0}
    ends: list[int] = []
    if target_len == 0:
        ends.append(0)
    for idx, char in enumerate(want, 1):
        if char in unreadable:
            positions = positions | {pos + 1 for pos in positions if pos < target_len}
        else:
            positions = {pos + 1 for pos in positions if pos < target_len and seen[pos] == char}
        if not positions:
            break
        if target_len in positions:
            ends.append(idx)
    return ends


def _target_has_punct_at(want: str, pos: int, tail: str, *, split_run: bool = False) -> bool:
    if pos >= len(want):
        return True
    if split_run and want[pos] in _MISREAD_CUT_CHARS:
        return True
    if want[pos] == tail[0]:
        return True
    span = want[pos : pos + len(tail)]
    return len(span) == len(tail) and all(c in _MISREAD_CUT_CHARS for c in span)


def _misread_ellipsis_base(
    no_count: str,
    want: str,
    unreadable: frozenset[str],
    *,
    allow_one_diff: bool = False,
) -> str | None:
    end = len(no_count)
    start = end
    while start > 0 and no_count[start - 1] in _MISREAD_CUT_CHARS:
        start -= 1
    run = no_count[start:end]
    if not (2 <= len(run) <= 4) or not any(c in _DOT_CUT_CHARS for c in run):
        return None
    for keep in range(len(run) - 2, -1, -1):
        tail = run[keep:]
        if not any(c in _DOT_CUT_CHARS for c in tail):
            continue
        base = no_count[: start + keep]
        if not base:
            continue
        ends = _prefix_end_indices(base, want[:-1], unreadable)
        if ends and not any(
            _target_has_punct_at(want, pos, tail, split_run=keep > 0) for pos in ends
        ):
            return base
    if allow_one_diff:
        for keep in range(len(run) - 2, -1, -1):
            tail = run[keep:]
            if not any(c in _DOT_CUT_CHARS for c in tail):
                continue
            if keep > 0 and want[start : start + keep] != run[:keep]:
                continue
            base = no_count[: start + keep]
            if not base or len(base) >= len(want):
                continue
            if _prefix_end_indices(base, want[:-1], unreadable):
                continue
            if sum(b != w for b, w in zip(base, want, strict=False)) <= 1 and not _target_has_punct_at(
                want, len(base), tail, split_run=keep > 0
            ):
                return base
    return None


def _rival_compatible(base: str, target: str, unreadable: frozenset[str]) -> bool:
    if not base:
        return False
    forms = getattr(target, "rival_forms", None)
    if forms is None:
        forms = _build_rival_forms(getattr(target, "rivals", ()))
    return any(
        _chars_compatible(base, form, unreadable, prefix=True, wildcard_symbols=True)
        for form in forms
    )


def shows_target_name(text: str, target: str) -> bool:
    """Return True when one OCR line shows exactly ``target`` (with optional group count)."""
    want = normalize_ui_text(target)
    if not want or (_cut_short(text) and not _cut_short(target)):
        return False
    forms = {normalize_ui_text(text)}
    if getattr(target, "is_group", False):
        forms.add(strip_member_count(text))
    if getattr(target, "by_core", False):
        return alnum_core(target) in {alnum_core(form) for form in forms}
    return want in forms


def cut_or_unreadable_match(text: str, target: str, *, allow_cut: bool = True) -> bool:
    """Match a truncated group title or rare OCR-dictionary-missing characters with rival protection."""
    if not getattr(target, "rivals_complete", False):
        return False
    want = normalize_ui_text(target)
    norm = normalize_ui_text(text)
    if not want or not norm:
        return False
    unreadable: frozenset[str] = getattr(target, "unreadable", frozenset())
    unread_count = sum(1 for c in want if c in unreadable)
    if unread_count > MAX_TARGET_UNREADABLE or len(want) - unread_count < 4:
        return False
    is_group = bool(getattr(target, "is_group", False))
    if is_group:
        no_count = _COUNT_RE.sub("", norm)
        has_count = no_count != norm
    else:
        no_count, has_count = norm, False
    if norm == want or (is_group and no_count == want):
        return False
    if has_count and not (_cut_short(norm) and not _cut_short(target)):
        if _chars_compatible(norm, want, unreadable, prefix=False):
            return not _rival_compatible(norm, target, unreadable) and not _rival_compatible(
                no_count, target, unreadable
            )
    base = _END_CUT_RE.sub("", no_count)
    has_ellipsis = base != no_count
    if has_ellipsis and base:
        tail = no_count[len(base) :]
        ends = _prefix_end_indices(base, want[:-1], unreadable)
        if ends and any(want[pos : pos + len(tail)] == tail for pos in ends):
            base, has_ellipsis = no_count, False
    if not has_ellipsis and not (_cut_short(base) and not _cut_short(target)):
        if _chars_compatible(base, want, unreadable, prefix=False):
            return not _rival_compatible(base, target, unreadable)
    if not allow_cut or not is_group or not has_count:
        return False
    if has_ellipsis and base and not (_cut_short(base) and not _cut_short(target)):
        if len(base) >= 8 and _chars_compatible(base, want[:-1], unreadable, prefix=True):
            return not _rival_compatible(base, target, unreadable)
    misread_base = _misread_ellipsis_base(no_count, want, unreadable)
    if (
        misread_base
        and len(misread_base) >= 8
        and not (_cut_short(misread_base) and not _cut_short(target))
    ):
        return not _rival_compatible(misread_base, target, unreadable)
    if has_ellipsis or (_cut_short(no_count) and not _cut_short(target)):
        return False
    if _display_width(no_count) < MIN_NO_ELLIPSIS_WIDTH:
        return False
    if not _chars_compatible(no_count, want[:-1], unreadable, prefix=True):
        return False
    return not _rival_compatible(no_count, target, unreadable)


def _harmless_beside(text: str, target: str, *, allow_debris: bool = True) -> bool:
    clean = normalize_ui_text(text)
    if _cut_short(clean):
        return False
    if _BESIDE_COUNT_RE.fullmatch(clean):
        return bool(getattr(target, "is_group", False))
    core = alnum_core(clean)
    return not core or (
        allow_debris
        and bool(getattr(target, "by_core", False))
        and len(core) <= 2
        and core.isascii()
    )


def _external_tag_allowed(target: str) -> bool:
    if not getattr(target, "is_group", False) or not getattr(target, "rivals_complete", False):
        return False
    want_core = alnum_core(target).casefold()
    if not want_core:
        return False
    prefix = want_core + "外部"
    forms = getattr(target, "rival_forms", None)
    if forms is None:
        forms = _build_rival_forms(getattr(target, "rivals", ()))
    unreadable: frozenset[str] = getattr(target, "unreadable", frozenset())
    unread_cf = frozenset(c.casefold() for c in unreadable) if unreadable else frozenset()
    for form in forms:
        rival_core = alnum_core(form).casefold()
        if rival_core.startswith(prefix):
            return False
        if unread_cf and _chars_compatible(prefix, rival_core, unread_cf, prefix=True):
            return False
    return True


def _is_external_tag(
    line: ScreenLine,
    hit: ScreenLine,
    counts: Sequence[ScreenLine],
    *,
    allow_below: bool,
) -> bool:
    if line.score < DEFAULT_MIN_OCR_SCORE or normalize_ui_text(line.text) != "外部":
        return False
    dy = round(line.y - hit.y, 6)
    if abs(dy) < 0.012:
        min_x = max([hit.x, *(c.x for c in counts if abs(c.y - hit.y) < 0.012)])
        return line.x > min_x
    return allow_below and 0.012 <= dy <= 0.030


def _beside_ok(
    others: Iterable[ScreenLine],
    hit: ScreenLine,
    target: str,
    *,
    allow_debris: bool = True,
    allow_below_external: bool = False,
) -> bool:
    other_list = list(others)
    counts = [ln for ln in other_list if _BESIDE_COUNT_RE.fullmatch(normalize_ui_text(ln.text))]
    if strip_member_count(hit.text) != normalize_ui_text(hit.text):
        counts.append(hit)
    externals = [
        ln
        for ln in other_list
        if _is_external_tag(ln, hit, counts, allow_below=allow_below_external)
    ]
    if externals:
        if len(externals) > 1 or not _external_tag_allowed(target):
            return False
        ext_ids = {id(ln) for ln in externals}
        other_list = [ln for ln in other_list if id(ln) not in ext_ids]
    if not all(_harmless_beside(ln.text, target, allow_debris=allow_debris) for ln in other_list):
        return False
    debris = [ln for ln in other_list if ln not in counts and alnum_core(ln.text)]
    same_row_ext = [ln for ln in externals if abs(ln.y - hit.y) < 0.012]
    return (
        len(counts) <= 1
        and sum(len(alnum_core(ln.text)) for ln in debris) <= 2
        and all(abs(ln.y - hit.y) < 0.012 for ln in debris)
        and all(ln.x < counts[0].x for ln in debris if counts)
        and all(ln.x < same_row_ext[0].x for ln in debris if same_row_ext)
    )


def _alone_on_row(
    lines: Iterable[ScreenLine],
    hit: ScreenLine,
    target: str,
    *,
    half: float = 0.012,
    right: float = 0.85,
    allow_debris: bool = True,
) -> bool:
    return _beside_ok(
        [
            ln
            for ln in lines
            if ln is not hit and abs(ln.y - hit.y) < half and 0.15 < ln.x < right
        ],
        hit,
        target,
        allow_debris=allow_debris,
    )


def _dm_status_ok(
    status_lines: Sequence[ScreenLine],
    section_headers: frozenset[str] = DEFAULT_SECTION_HEADERS,
) -> bool:
    texts = [normalize_ui_text(ln.text) for ln in status_lines]
    joined = "".join(
        normalize_ui_text(ln.text) for ln in sorted(status_lines, key=lambda ln: ln.x)
    )
    for text in (*texts, joined):
        if "@" in text or "外部" in text or text in section_headers:
            return False
    return True


def title_matches_target(
    lines: Iterable[ScreenLine],
    target: str,
    *,
    section_headers: frozenset[str] = DEFAULT_SECTION_HEADERS,
) -> bool:
    """Verify the active screen title bar shows ``target`` uniquely with no conflicting text."""
    bar = [ln for ln in lines if 0.055 < ln.y < 0.1 and 0.15 < ln.x < 0.78]
    hits = [ln for ln in bar if ln.score >= DEFAULT_MIN_OCR_SCORE and shows_target_name(ln.text, target)]
    if hits:
        if len(hits) != 1:
            return False
        hit = hits[0]
        others = [ln for ln in bar if ln is not hit]
        if not getattr(target, "is_group", False) and len(normalize_ui_text(target)) <= 8:
            status = [ln for ln in others if 0.014 <= round(ln.y - hit.y, 6) <= 0.030]
            if status:
                if not _dm_status_ok(status, section_headers):
                    return False
                status_ids = {id(ln) for ln in status}
                others = [ln for ln in others if id(ln) not in status_ids]
        return _beside_ok(others, hit, target, allow_below_external=True)

    if getattr(target, "is_group", False) and getattr(target, "rivals_complete", False):
        counts = [
            ln
            for ln in bar
            if ln.score >= DEFAULT_MIN_OCR_SCORE and _COUNT_RE.fullmatch(normalize_ui_text(ln.text))
        ]
        if len(counts) == 1:
            count = counts[0]
            same_row = [
                ln
                for ln in bar
                if ln is not count
                and ln.score >= DEFAULT_MIN_OCR_SCORE
                and ln.x < count.x
                and abs(ln.y - count.y) < 0.012
            ]
            if same_row:
                matched = [ln for ln in same_row if cut_or_unreadable_match(ln.text + count.text, target)]
                return len(matched) == 1 and _beside_ok(
                    [ln for ln in bar if ln is not matched[0]],
                    matched[0],
                    target,
                    allow_debris=False,
                    allow_below_external=True,
                )

    matched = [
        ln
        for ln in bar
        if ln.score >= DEFAULT_MIN_OCR_SCORE and cut_or_unreadable_match(ln.text, target)
    ]
    if matched:
        return len(matched) == 1 and _beside_ok(
            [ln for ln in bar if ln is not matched[0]],
            matched[0],
            target,
            allow_debris=False,
            allow_below_external=True,
        )
    return False


def _query_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text or "").casefold() if c.isalnum())


def _trailing_cut_prefix(text: str) -> str | None:
    norm = normalize_ui_text(text)
    base = _END_CUT_RE.sub("", norm)
    return base if base != norm else None


def _is_unreadable_char(char: str, unread: frozenset[str]) -> bool:
    return bool(unread) and any(
        c in unread for c in unicodedata.normalize("NFKC", char).casefold()
    )


def _query_segments(text: str, unread: frozenset[str]) -> list[str]:
    segments: list[str] = []
    for chunk in _SEGMENT_RE.findall(text):
        if not unread:
            segments.append(chunk)
            continue
        start = 0
        for idx, char in enumerate(chunk):
            if _is_unreadable_char(char, unread):
                if idx > start:
                    segments.append(chunk[start:idx])
                start = idx + 1
        if start < len(chunk):
            segments.append(chunk[start:])
    return segments


def select_collision_free_short_query(
    target: TargetSpec,
    *,
    min_len: int = SHORT_QUERY_MIN_LEN,
    max_len: int = SHORT_QUERY_MAX_LEN,
) -> str | None:
    """Select a contiguous short query substring proven not to collide with any rival name.

    Returns ``None`` whenever uniqueness cannot be guaranteed (caller must fall back to the
    full target name). The returned short query is for search-box input ONLY; result rows and
    the destination title bar must still be verified against the full ``TargetSpec``.
    """
    if not isinstance(target, TargetSpec) or not target.is_group or not target.rivals_complete or not target.rival_forms:
        return None
    full = _query_key(target)
    punct = any(unicodedata.category(c).startswith("P") for c in target)
    if not full or full.isdigit() or (len(full) < 9 and not (punct and len(full) >= 6)):
        return None
    rival_keys: list[str] = []
    for form in target.rival_forms:
        key = _query_key(form)
        if not key:
            continue
        if key == full:
            return None
        cut_prefix = _trailing_cut_prefix(form)
        if cut_prefix is not None:
            prefix_key = _query_key(cut_prefix)
            if not prefix_key or full.startswith(prefix_key) or prefix_key.startswith(full):
                return None
        rival_keys.append(key)
    if not rival_keys:
        return None

    unread = frozenset(
        c for ch in target.unreadable for c in unicodedata.normalize("NFKC", ch).casefold()
    )
    for segment in _query_segments(str(target), unread):
        for size in range(min_len, min(max_len, len(segment)) + 1):
            word = segment[:size]
            key = _query_key(word)
            if len(key) < min_len or len(key) >= len(full) or key.isdigit() or _DATE_RE.search(key):
                continue
            han = sum(1 for c in key if "\u3400" <= c <= "\u9fff")
            if han < 2 and sum(1 for c in key if c.isascii() and c.isalpha()) < 3:
                continue
            if any(c in unread for c in key) or any(key in rival for rival in rival_keys):
                continue
            return word
    return None


def _strip_leading_symbols(text: str) -> str:
    index = 0
    while index < len(text) and not text[index].isalnum():
        index += 1
    return text[index:]


def verify_short_query_echo(
    lines: Sequence[ScreenLine],
    query: str,
    *,
    max_y: float = 0.11,
) -> bool:
    """Short-query search box echo must match the exact whole line (rejects stale text/fragments)."""
    want = normalize_ui_text(query)
    return bool(want) and any(
        line.y < max_y and normalize_ui_text(line.text) == want for line in lines
    )


def verify_search_box_echo(
    lines: Sequence[ScreenLine],
    query: str,
    *,
    unreadable: frozenset[str] = frozenset(),
    allow_relax: bool = False,
    max_y: float = 0.11,
) -> bool:
    """Verify the pasted search query landed in the search box (handles scrolled tails & rare chars)."""
    want = normalize_ui_text(query)
    if not want:
        return False
    unread_count = sum(1 for c in want if c in unreadable)
    can_relax = allow_relax and unread_count <= MAX_TARGET_UNREADABLE
    exact_want = len(want) - unread_count
    for line in lines:
        if line.y >= max_y:
            continue
        seen = normalize_ui_text(line.text)
        if want in seen:
            return True
        if not can_relax:
            continue
        if unread_count and exact_want >= 4:
            for span in range(exact_want, len(want) + 1):
                if span > len(seen):
                    break
                for start in range(len(seen) - span + 1):
                    if _chars_compatible(seen[start : start + span], want, unreadable, prefix=False):
                        return True
        trimmed = _strip_leading_symbols(seen)
        candidates = [seen, trimmed]
        if trimmed[:1] in {"Q", "O"}:
            candidates.append(_strip_leading_symbols(trimmed[1:]))
        for cand in candidates:
            if len(cand) < 8 or len(cand) > len(want):
                continue
            max_tail = min(len(want), len(cand) + unread_count)
            for tail_len in range(len(cand), max_tail + 1):
                tail = want[-tail_len:]
                if sum(1 for c in tail if c not in unreadable) >= 4 and _chars_compatible(
                    cand, tail, unreadable, prefix=False
                ):
                    return True
    return False


def _section_titles(
    lines: Sequence[ScreenLine],
    section_headers: frozenset[str] = DEFAULT_SECTION_HEADERS,
) -> list[tuple[float, str]]:
    return sorted(
        (line.y, normalize_ui_text(line.text))
        for line in lines
        if line.x < 0.3 and normalize_ui_text(line.text) in section_headers
    )


def search_result_hits(
    lines: Sequence[ScreenLine],
    target: str,
    *,
    allowed_sections: frozenset[str],
    section_headers: frozenset[str] = DEFAULT_SECTION_HEADERS,
    top: float = 0.15,
) -> list[ScreenLine]:
    """Return exact target matches located under an allowed search section (never history/web)."""
    sections = _section_titles(lines, section_headers)
    hits: list[ScreenLine] = []
    for line in lines:
        if line.y <= top or line.score < DEFAULT_RESULT_OCR_SCORE:
            continue
        exact = shows_target_name(line.text, target)
        if not (exact or cut_or_unreadable_match(line.text, target, allow_cut=False)):
            continue
        if not _alone_on_row(lines, line, target, allow_debris=exact):
            continue
        above = [title for y, title in sections if y < line.y]
        if above and above[-1] in allowed_sections:
            hits.append(line)
    return hits


def truncated_group_hits(
    lines: Sequence[ScreenLine],
    target: str,
    *,
    group_section: str = "群聊",
    section_headers: frozenset[str] = DEFAULT_SECTION_HEADERS,
    top: float = 0.15,
) -> list[ScreenLine]:
    """Navigation-only fallback: ellipsized group rows matching a unique truncated prefix."""
    if not getattr(target, "is_group", False) or not getattr(target, "rivals_complete", False):
        return []
    want = normalize_ui_text(target)
    if len(want) <= 8:
        return []
    unreadable: frozenset[str] = getattr(target, "unreadable", frozenset())
    if sum(1 for c in want if c in unreadable) > MAX_TARGET_UNREADABLE:
        return []
    sections = _section_titles(lines, section_headers)
    hits: list[ScreenLine] = []
    for line in lines:
        if line.y <= top or line.score < DEFAULT_RESULT_OCR_SCORE:
            continue
        norm = normalize_ui_text(line.text)
        no_count = _COUNT_RE.sub("", norm)
        has_count = no_count != norm
        base = _END_CUT_RE.sub("", no_count)
        matched = False
        if base != no_count and base and not (_cut_short(base) and not _cut_short(target)):
            tail = no_count[len(base) :]
            ends = _prefix_end_indices(base, want[:-1], unreadable)
            if not (ends and any(want[pos : pos + len(tail)] == tail for pos in ends)) and not (
                not ends and want[len(base) : len(base) + len(tail)] == tail
            ):
                if 8 <= len(base) < len(want) and (
                    bool(ends) or sum(b != w for b, w in zip(base, want, strict=False)) <= 1
                ):
                    matched = True
        if not matched and has_count:
            misread_base = _misread_ellipsis_base(no_count, want, unreadable, allow_one_diff=True)
            if (
                misread_base
                and 8 <= len(misread_base) < len(want)
                and not (_cut_short(misread_base) and not _cut_short(target))
            ):
                matched = True
        if not matched or not _alone_on_row(lines, line, target, allow_debris=False):
            continue
        above = [title for y, title in sections if y < line.y]
        if above and above[-1] == group_section:
            hits.append(line)
    return hits


def has_modal_risk_signal(
    lines: Sequence[ScreenLine],
    *,
    risk_pattern: re.Pattern[str] = DEFAULT_RISK_RE,
    button_labels: frozenset[str] = DEFAULT_RISK_BUTTONS,
) -> bool:
    """Detect modal risk/verification/logout prompts (requires both warning text and action button)."""
    warned = any(risk_pattern.search(normalize_ui_text(ln.text)) for ln in lines)
    has_btn = any(normalize_ui_text(ln.text) in button_labels for ln in lines)
    return warned and has_btn


def verify_search_focus_transition(
    guard: InteractionGuard,
    read_lines: Callable[[], Sequence[ScreenLine]],
    *,
    expected_app: str,
    search_activity_fragment: str,
    target: str,
    attempts: int = 3,
    wait_s: float = 0.7,
    wait_fn: Callable[[float], None] | None = None,
    risk_check: Callable[[Sequence[ScreenLine]], bool] = has_modal_risk_signal,
) -> bool:
    """Verify focus left the search activity and stabilized on the exact target title."""
    sleeper = wait_fn or guard.probe.wait
    for attempt in range(max(1, int(attempts))):
        before = guard.check(expected_app)
        lines = list(read_lines())
        if risk_check(lines):
            raise PreemptionError("Modal security/risk prompt detected", code=ErrorCode.RISK_SIGNAL)
        after = guard.check(expected_app)
        activity = (after[1] or "").strip()
        if (
            before == after
            and after[0] == expected_app
            and bool(activity)
            and search_activity_fragment not in activity
            and title_matches_target(lines, target)
        ):
            return True
        if attempt + 1 < attempts:
            sleeper(wait_s)
    raise SearchVerificationError(
        f"Destination title did not match {str(target)!r} after leaving search",
        search_failure="title",
    )


# ---------------------------------------------------------------------------
# 4. Generic app-send / share-sheet exit verification state machine & PhaseJournal
# ---------------------------------------------------------------------------


class PhaseJournal:
    """Append-only fsynced attempt ledger proving whether commit/send was ever attempted."""

    def __init__(self, attempt_id: str, root: Path | str | None = None) -> None:
        if not ATTEMPT_ID_RE.fullmatch(attempt_id):
            raise InvalidArgsError(f"Invalid attempt_id {attempt_id!r}; expected 6..64 [A-Za-z0-9_-]")
        base = Path(root) if root is not None else default_data_dir()
        directory = base / "phase-journal"
        directory.mkdir(parents=True, exist_ok=True)
        self.attempt_id = attempt_id
        self.path = directory / f"{attempt_id}.jsonl"
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError as exc:
            raise PreemptionError(
                f"Attempt ID {attempt_id!r} was already used; refusing replay",
                code=ErrorCode.ATTEMPT_REUSED,
                exit_code=1,
            ) from exc
        self.events: list[tuple[str, int | None]] = []

    def write(self, event: str, index: int | None = None, code: str | None = None) -> None:
        if event not in JOURNAL_EVENTS:
            raise ValueError(f"Unsupported phase journal event: {event!r}")
        record: dict[str, Any] = {"ts": round(time.time(), 3), "event": event}
        if index is not None:
            record["index"] = index
        if code is not None:
            record["code"] = code
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.events.append((event, index))

    @property
    def submit_attempted(self) -> bool:
        return any(event == "submit_intent" for event, _ in self.events)

    @property
    def dirty(self) -> bool:
        """True when filled input/share state has not been confirmed cleared or handed to submit."""
        for event, _ in reversed(self.events):
            if event == "filled":
                return True
            if event in {"cleared", "submit_intent"}:
                return False
        return False

    def phase_summary(self) -> tuple[str, bool]:
        """Return ``(phase, cleared_before_submit)`` classification."""
        if self.submit_attempted:
            return "possibly_submitted", False
        if any(event == "filled" for event, _ in self.events):
            return "filled_not_submitted", not self.dirty
        return "untouched", False


@dataclass(frozen=True)
class ShareDialogTarget:
    send: ScreenLine


@dataclass(frozen=True)
class ShareExitStatus:
    exited: bool
    reason: str
    risk_detected: bool = False
    foreground: tuple[str, str] = ("", "")


def is_share_picker_open(
    lines: Iterable[ScreenLine],
    *,
    picker_titles: frozenset[str] = DEFAULT_SHARE_PICKER_TITLES,
) -> bool:
    return any(ln.y < 0.13 and normalize_ui_text(ln.text) in picker_titles for ln in lines)


def is_share_confirm_shown(
    lines: Sequence[ScreenLine],
    *,
    send_label: str = "发送",
    cancel_label: str = "取消",
    to_prefix: str = "发送给",
) -> bool:
    words = [normalize_ui_text(ln.text) for ln in lines]
    return (
        words.count(normalize_ui_text(send_label)) == 1
        and words.count(normalize_ui_text(cancel_label)) == 1
        and sum(w.startswith(normalize_ui_text(to_prefix)) for w in words) == 1
    )


def verify_share_dialog(
    lines: Sequence[ScreenLine],
    target: str,
    *,
    send_label: str = "发送",
    cancel_label: str = "取消",
    to_prefix: str = "发送给",
) -> ShareDialogTarget | None:
    """Accept only one Send/Cancel dialog whose recipient row uniquely matches ``target``."""
    send_norm = normalize_ui_text(send_label)
    cancel_norm = normalize_ui_text(cancel_label)
    to_norm = normalize_ui_text(to_prefix)
    send = [ln for ln in lines if normalize_ui_text(ln.text) == send_norm]
    cancel = [ln for ln in lines if normalize_ui_text(ln.text) == cancel_norm]
    to = [ln for ln in lines if normalize_ui_text(ln.text).startswith(to_norm)]
    if len(send) != 1 or len(cancel) != 1 or len(to) != 1 or abs(send[0].y - cancel[0].y) > 0.015:
        return None
    row = [
        ln
        for ln in lines
        if to[0].y + 0.02 < ln.y < min(to[0].y + 0.07, send[0].y) and 0.15 < ln.x < 0.85
    ]
    named = [
        ln
        for ln in row
        if ln.score >= DEFAULT_MIN_OCR_SCORE
        and (shows_target_name(ln.text, target) or cut_or_unreadable_match(ln.text, target, allow_cut=False))
    ]
    if len(named) != 1 or not _beside_ok(
        [ln for ln in row if ln is not named[0]],
        named[0],
        target,
        allow_debris=shows_target_name(named[0].text, target),
    ):
        return None
    return ShareDialogTarget(send=send[0])


def is_share_ui_visible(
    lines: Sequence[ScreenLine],
    *,
    picker_titles: frozenset[str] = DEFAULT_SHARE_PICKER_TITLES,
    send_label: str = "发送",
    cancel_label: str = "取消",
    to_prefix: str = "发送给",
) -> bool:
    words = {normalize_ui_text(ln.text) for ln in lines}
    return (
        is_share_picker_open(lines, picker_titles=picker_titles)
        or {normalize_ui_text(send_label), normalize_ui_text(cancel_label)} <= words
        or any(w.startswith(normalize_ui_text(to_prefix)) for w in words)
    )


def _is_outside_share_foreground(
    foreground: tuple[str, str],
    *,
    target_app: str,
    home_package: str,
    outside_activities: Sequence[str],
) -> bool:
    package, activity = foreground
    return bool(
        (home_package and package == home_package)
        or (package == target_app and any(activity.endswith(suffix) for suffix in outside_activities))
    )


def _maybe_sent_by_human(
    lines: Sequence[ScreenLine],
    *,
    prefixes: Sequence[str] = DEFAULT_MAYBE_SENT_PREFIXES,
) -> bool:
    norm_prefixes = tuple(normalize_ui_text(p) for p in prefixes)
    return is_share_confirm_shown(lines) or any(
        normalize_ui_text(ln.text).startswith(norm_prefixes) for ln in lines
    )


def verify_share_sheet_exit(
    guard: InteractionGuard,
    read_lines: Callable[[], Sequence[ScreenLine]],
    *,
    target_app: str,
    home_package: str,
    outside_activities: Sequence[str],
    attempts: int = 3,
    wait_s: float = 1.2,
    wait_fn: Callable[[float], None] | None = None,
    risk_check: Callable[[Sequence[ScreenLine]], bool] = has_modal_risk_signal,
    picker_titles: frozenset[str] = DEFAULT_SHARE_PICKER_TITLES,
) -> ShareExitStatus:
    """Positive-proof post-submit exit verifier for system share sheets.

    Only confirms exit when OCR returns non-empty lines with NO share picker/confirm box AND
    foreground is positively verified as either ``home_package`` or one of ``outside_activities``
    of ``target_app`` (rejects blank screens, unknown overlay apps, or persistent share UI).
    """
    sleeper = wait_fn or guard.probe.wait
    last_fg: tuple[str, str] = ("", "")
    for _ in range(max(1, int(attempts))):
        sleeper(wait_s)
        lines = list(read_lines())
        if risk_check(lines):
            return ShareExitStatus(exited=False, reason="risk_signal", risk_detected=True, foreground=last_fg)
        fg = guard.check(timed=False)
        last_fg = fg
        if (
            lines
            and not is_share_ui_visible(lines, picker_titles=picker_titles)
            and _is_outside_share_foreground(
                fg,
                target_app=target_app,
                home_package=home_package,
                outside_activities=outside_activities,
            )
        ):
            return ShareExitStatus(exited=True, reason="outside_share_confirmed", foreground=fg)
    return ShareExitStatus(exited=False, reason="share_exit_unconfirmed", foreground=last_fg)


def abandon_share_sheet(
    guard: InteractionGuard,
    read_lines: Callable[[], Sequence[ScreenLine]],
    press_back: Callable[[], None],
    *,
    target_app: str,
    home_package: str,
    outside_activities: Sequence[str],
    seen_stages: set[str],
    journal: PhaseJournal | None = None,
    item_index: int | None = None,
    abandon_timeout_s: float = DEFAULT_ABANDON_TIMEOUT_S,
    wait_fn: Callable[[float], None] | None = None,
    risk_check: Callable[[Sequence[ScreenLine]], bool] = has_modal_risk_signal,
    picker_titles: frozenset[str] = DEFAULT_SHARE_PICKER_TITLES,
) -> ShareExitStatus:
    """State-machine abandonment for an interrupted share sheet.

    Only records ``cleared`` in ``journal`` when every opened stage is positively recognized and
    backed out (confirm dialog -> picker -> verified outside-share page) with zero human touch,
    zero ``maybe_sent`` traces, and zero modal risk prompts (including a post-exit check).
    """
    sleeper = wait_fn or guard.probe.wait
    end = guard.clock() + max(0.5, float(abandon_timeout_s))
    try:
        guard.assert_untouched()
        if "launched" in seen_stages:
            if "picker" not in seen_stages:
                return ShareExitStatus(exited=False, reason="picker_never_confirmed")
            if "dialog" in seen_stages:
                lines = list(read_lines())
                if risk_check(lines):
                    return ShareExitStatus(exited=False, reason="risk_signal", risk_detected=True)
                if not is_share_confirm_shown(lines):
                    return ShareExitStatus(exited=False, reason="confirm_dialog_vanished")
                guard.check(target_app, timed=False)
                press_back()
                sleeper(0.7)

            for _ in range(4):
                lines = []
                for attempt in range(4):
                    if attempt:
                        sleeper(1.2)
                    guard.check(target_app, timed=False)
                    lines = list(read_lines())
                    if risk_check(lines):
                        return ShareExitStatus(exited=False, reason="risk_signal", risk_detected=True)
                    if is_share_picker_open(lines, picker_titles=picker_titles) or guard.clock() > end:
                        break
                if (
                    not is_share_picker_open(lines, picker_titles=picker_titles)
                    or _maybe_sent_by_human(lines)
                    or guard.clock() > end
                ):
                    return ShareExitStatus(exited=False, reason="picker_not_confirmed_or_sent")

                guard.check(target_app, timed=False)
                press_back()
                left = False
                last_fg: tuple[str, str] = ("", "")
                for _ in range(3):
                    if guard.clock() > end:
                        return ShareExitStatus(exited=False, reason="abandon_timeout")
                    sleeper(0.7)
                    guard.assert_untouched()
                    after = list(read_lines())
                    if risk_check(after):
                        return ShareExitStatus(exited=False, reason="risk_signal", risk_detected=True)
                    if _maybe_sent_by_human(after):
                        return ShareExitStatus(exited=False, reason="maybe_sent_detected")
                    fg = guard.check(timed=False)
                    last_fg = fg
                    outside = _is_outside_share_foreground(
                        fg,
                        target_app=target_app,
                        home_package=home_package,
                        outside_activities=outside_activities,
                    )
                    left = outside and not is_share_ui_visible(after, picker_titles=picker_titles)
                    if left or (not outside and is_share_picker_open(after, picker_titles=picker_titles)):
                        break
                if left:
                    # Final safety check after leaving share sheet
                    final_lines = list(read_lines())
                    if risk_check(final_lines):
                        return ShareExitStatus(
                            exited=False,
                            reason="risk_signal",
                            risk_detected=True,
                            foreground=last_fg,
                        )
                    guard.assert_untouched()
                    if journal is not None:
                        journal.write("cleared", item_index)
                    return ShareExitStatus(
                        exited=True,
                        reason="abandoned_and_cleared",
                        foreground=last_fg,
                    )
            return ShareExitStatus(exited=False, reason="failed_to_leave_picker")

        guard.assert_untouched()
        if journal is not None:
            journal.write("cleared", item_index)
        return ShareExitStatus(exited=True, reason="never_launched_cleared")
    except PreemptionError as exc:
        return ShareExitStatus(exited=False, reason=str(exc.code).lower())
    except Exception:
        return ShareExitStatus(exited=False, reason="abandon_error")
