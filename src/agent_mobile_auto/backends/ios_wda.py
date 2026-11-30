"""Loopback-only iOS WebDriverAgent (WDA) HTTP client with port ownership lock and signing alerts."""

from __future__ import annotations

import base64
import http.client
import json
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent_mobile_auto.backends.ios_device import PNG_SIG
from agent_mobile_auto.errors import PortOwnershipError, UncertainActionError
from agent_mobile_auto.lease import pid_exists
from agent_mobile_auto.paths import default_state_dir

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
W3C_ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"


class IosWdaError(RuntimeError):
    """Raised when WDA HTTP commands or session initialization fail."""


def port_owner_path(port: int, *, state_dir: Path | str | None = None) -> Path:
    base = Path(state_dir) if state_dir is not None else default_state_dir()
    return base / f"wda-port-{int(port)}.json"


def read_port_owner(port: int, *, state_dir: Path | str | None = None) -> dict[str, Any] | None:
    path = port_owner_path(port, state_dir=state_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def write_port_owner(
    port: int,
    udid: str,
    *,
    runner_pid: int | None = None,
    forward_pid: int | None = None,
    state_dir: Path | str | None = None,
) -> Path:
    path = port_owner_path(port, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "port": int(port),
        "udid": udid.strip(),
        "runner_pid": runner_pid,
        "forward_pid": forward_pid,
        "owner_pid": os.getpid(),
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def clear_port_owner(
    port: int,
    *,
    expected_udid: str | None = None,
    state_dir: Path | str | None = None,
) -> None:
    path = port_owner_path(port, state_dir=state_dir)
    if not path.exists():
        return
    if expected_udid is not None:
        cur = read_port_owner(port, state_dir=state_dir)
        if cur and cur.get("udid") and cur.get("udid") != expected_udid.strip():
            return
    path.unlink(missing_ok=True)


def verify_port_owner(
    port: int,
    expected_udid: str,
    *,
    require_owner: bool = False,
    port_is_live: bool = False,
    state_dir: Path | str | None = None,
) -> None:
    """Fail closed if a loopback WDA port is unverified or bound to a different iOS UDID."""
    cur = read_port_owner(port, state_dir=state_dir)
    if not cur:
        if require_owner:
            raise PortOwnershipError(
                f"WDA port {port} has no verified UDID ownership record for {expected_udid}; "
                "register port owner or start WDA via a managed session first"
            )
        return
    bound_udid = str(cur.get("udid") or "").strip()
    if not bound_udid:
        if require_owner:
            raise PortOwnershipError(
                f"WDA port {port} owner record has empty udid; expected {expected_udid}"
            )
        return
    if bound_udid == expected_udid.strip():
        return
    pids = [cur.get("forward_pid"), cur.get("runner_pid"), cur.get("owner_pid")]
    if port_is_live or any(isinstance(pid, int) and pid > 0 and pid_exists(pid) for pid in pids):
        raise PortOwnershipError(
            f"WDA port {port} is owned by another iOS device (udid={bound_udid}); "
            f"assign a distinct --wda-port for {expected_udid}"
        )


def signing_expiry_warning(
    signing_expires_at: str | None,
    *,
    now: datetime | None = None,
    warn_hours: float = 24.0,
) -> dict[str, Any]:
    """Evaluate 7-day free Apple signing expiration status."""
    if not signing_expires_at or not str(signing_expires_at).strip():
        return {
            "signing_expires_at": None,
            "remaining_hours": None,
            "expired": False,
            "warning": False,
        }
    raw = str(signing_expires_at).strip()
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        expires_dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        return {
            "signing_expires_at": raw,
            "remaining_hours": None,
            "expired": False,
            "warning": False,
            "error": f"invalid signing_expires_at: {exc}",
        }
    if expires_dt.tzinfo is None:
        expires_dt = expires_dt.replace(tzinfo=UTC)
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    remaining_hours = round((expires_dt - current).total_seconds() / 3600.0, 2)
    expired = remaining_hours <= 0.0
    return {
        "signing_expires_at": raw,
        "remaining_hours": remaining_hours,
        "expired": expired,
        "warning": expired or remaining_hours < warn_hours,
    }


def _extract_element_id(obj: Any) -> str:
    if isinstance(obj, dict):
        if W3C_ELEMENT_KEY in obj:
            return str(obj[W3C_ELEMENT_KEY])
        if "ELEMENT" in obj:
            return str(obj["ELEMENT"])
    raise IosWdaError(f"Unexpected WDA element payload: {obj!r}")


class IosWdaBackend:
    """Loopback-only W3C WebDriverAgent HTTP client for a single iOS UDID."""

    def __init__(
        self,
        udid: str,
        *,
        host: str = "127.0.0.1",
        port: int = 8100,
        timeout: float = 30.0,
        wda_bundle_id: str | None = None,
        signing_expires_at: str | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        if not udid or not udid.strip():
            raise ValueError("udid must be non-empty")
        clean_host = host.strip().lower()
        if clean_host not in LOOPBACK_HOSTS:
            raise ValueError(f"WDA host must be loopback (127.0.0.1/localhost), got {host!r}")
        self.udid = udid.strip()
        self.host = clean_host
        self.port = int(port)
        self.timeout = float(timeout)
        self.wda_bundle_id = wda_bundle_id
        self.signing_expires_at = signing_expires_at
        self.state_dir = state_dir
        self.session_id: str | None = None
        self.base_url = f"http://{self.host}:{self.port}"

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        mutating: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if raw is not None else {}
        req = urllib.request.Request(url, data=raw, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                data = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(data) if data.strip() else {}
                return parsed if isinstance(parsed, dict) else {"value": parsed}
        except (
            TimeoutError,
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
            ConnectionResetError,
            BrokenPipeError,
        ) as exc:
            if mutating:
                raise UncertainActionError(
                    f"Mutating WDA {method} {path} had uncertain network outcome: {exc}"
                ) from exc
            raise IosWdaError(f"WDA {method} {path} failed: {exc}") from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise IosWdaError(f"WDA {method} {path} HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            if mutating and isinstance(exc.reason, TimeoutError):
                raise UncertainActionError(f"Mutating WDA {method} {path} timed out: {exc}") from exc
            raise IosWdaError(f"WDA {method} {path} unreachable: {exc}") from exc

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status", timeout=min(self.timeout, 10.0))

    def ensure_session(self) -> str:
        if self.session_id:
            return self.session_id
        st = self.status()
        sid = st.get("sessionId")
        if sid:
            self.session_id = str(sid)
            return self.session_id
        created = self._request(
            "POST",
            "/session",
            {"capabilities": {"alwaysMatch": {"shouldWaitForQuiescence": False}}},
        )
        sid = created.get("sessionId") or (
            created.get("value", {}).get("sessionId") if isinstance(created.get("value"), dict) else None
        )
        if not sid:
            raise IosWdaError(f"WDA did not return a sessionId: {created!r}")
        self.session_id = str(sid)
        self._apply_perf_settings()
        return self.session_id

    def _apply_perf_settings(self) -> None:
        if not self.session_id:
            return
        try:
            self._request(
                "POST",
                f"/session/{self.session_id}/appium/settings",
                {"settings": {"snapshotMaxDepth": 25, "waitForIdleTimeout": 0}},
                timeout=5.0,
            )
        except IosWdaError:
            pass

    def window_size(self) -> tuple[int, int]:
        sid = self.ensure_session()
        resp = self._request("GET", f"/session/{sid}/window/size")
        val = resp.get("value") if isinstance(resp.get("value"), dict) else resp
        return int(val.get("width", 390)), int(val.get("height", 844))

    def active_app_info(self) -> dict[str, Any]:
        resp = self._request("GET", "/wda/activeAppInfo")
        val = resp.get("value")
        return val if isinstance(val, dict) else {}

    def source_xml(self) -> str:
        resp = self._request("GET", "/source?format=xml")
        val = resp.get("value")
        if not isinstance(val, str) or not val.strip():
            raise IosWdaError("WDA /source returned empty XML")
        return val

    def screenshot_bytes(self) -> bytes:
        resp = self._request("GET", "/screenshot")
        b64 = resp.get("value")
        if not isinstance(b64, str) or not b64:
            raise IosWdaError("WDA /screenshot returned empty payload")
        data = base64.b64decode(b64)
        if not data.startswith(PNG_SIG):
            raise IosWdaError(f"WDA /screenshot did not decode to PNG (len={len(data)})")
        return data

    def tap(self, x: int, y: int) -> None:
        sid = self.ensure_session()
        actions = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y)},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 50},
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ]
        }
        self._request("POST", f"/session/{sid}/actions", actions, mutating=True)

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
        sid = self.ensure_session()
        actions = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": int(x), "y": int(y)},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": max(200, int(duration_ms))},
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ]
        }
        self._request("POST", f"/session/{sid}/actions", actions, mutating=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        sid = self.ensure_session()
        actions = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": int(x1), "y": int(y1)},
                        {"type": "pointerDown", "button": 0},
                        {
                            "type": "pointerMove",
                            "duration": max(50, int(duration_ms)),
                            "x": int(x2),
                            "y": int(y2),
                        },
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ]
        }
        self._request("POST", f"/session/{sid}/actions", actions, mutating=True)

    def find_elements(self, using: str, value: str) -> list[str]:
        sid = self.ensure_session()
        resp = self._request("POST", f"/session/{sid}/elements", {"using": using, "value": value})
        raw = resp.get("value")
        if not isinstance(raw, list):
            return []
        ids: list[str] = []
        for item in raw:
            try:
                ids.append(_extract_element_id(item))
            except IosWdaError:
                continue
        return ids

    def element_attribute(self, element_id: str, attr: str) -> Any:
        sid = self.ensure_session()
        resp = self._request(
            "GET",
            f"/session/{sid}/element/{quote(element_id, safe='')}/attribute/{quote(attr, safe='')}",
        )
        return resp.get("value")

    def element_clear(self, element_id: str) -> None:
        sid = self.ensure_session()
        self._request(
            "POST",
            f"/session/{sid}/element/{quote(element_id, safe='')}/clear",
            {},
            mutating=True,
        )

    def element_send_keys(self, element_id: str, text: str) -> None:
        sid = self.ensure_session()
        self._request(
            "POST",
            f"/session/{sid}/element/{quote(element_id, safe='')}/value",
            {"value": list(text)},
            mutating=True,
        )

    def type_text(self, text: str) -> None:
        sid = self.ensure_session()
        self._request("POST", f"/session/{sid}/wda/keys", {"value": list(text)}, mutating=True)

    def press_button(self, name: str) -> None:
        self._request("POST", "/wda/pressButton", {"name": name}, mutating=True)

    def homescreen(self) -> None:
        self._request("POST", "/wda/homescreen", {}, mutating=True)

    def activate_app(self, bundle_id: str) -> None:
        sid = self.ensure_session()
        self._request(
            "POST",
            f"/session/{sid}/wda/apps/activate",
            {"bundleId": bundle_id},
            mutating=True,
        )

    def terminate_app(self, bundle_id: str) -> bool:
        sid = self.ensure_session()
        resp = self._request(
            "POST",
            f"/session/{sid}/wda/apps/terminate",
            {"bundleId": bundle_id},
            mutating=True,
        )
        return bool(resp.get("value"))

    def open_url(self, url: str) -> None:
        sid = self.ensure_session()
        self._request("POST", f"/session/{sid}/url", {"url": url.strip()}, mutating=True)

    def health_check(self) -> dict[str, Any]:
        sig = signing_expiry_warning(self.signing_expires_at)
        try:
            st = self.status()
            val = st.get("value") if isinstance(st.get("value"), dict) else st
            ready = bool(val.get("ready")) if isinstance(val, dict) else False
            return {
                "ok": ready,
                "url": self.base_url,
                "ready": ready,
                "os": val.get("os") if isinstance(val, dict) else None,
                "signing": sig,
            }
        except IosWdaError as exc:
            return {
                "ok": False,
                "url": self.base_url,
                "ready": False,
                "error": str(exc),
                "signing": sig,
            }

    def close(self) -> None:
        self.session_id = None
