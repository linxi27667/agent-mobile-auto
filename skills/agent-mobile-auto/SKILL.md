---
name: agent-mobile-auto
description: Cross-platform Android and iOS physical device automation via agent-mobile CLI & MCP server. Use when listing connected phones, reading compact/diff UI snapshots, capturing Set-of-Mark (SoM) annotated screenshots, running multi-step batch pipelines, or enforcing exclusive device leases and manual takeover locks.
---

# Mobile Automation (`agent-mobile-auto`)

Drive real Android (`uiautomator2` persistent RPC / `adb` fallback) and non-jailbroken iOS (`pymobiledevice3` + loopback `WebDriverAgent`) devices through explicit IDs, scoped refs (`@snap_id:e01`), exclusive leases, and structured JSON envelopes.

## Standard Loop

1. **Pin target device explicitly**: run `agent-mobile devices` and always pass `--platform <android|ios> --device <serial|udid>`. Never rely on implicit first-device selection.
2. **Run preflight (`doctor`)**: verify live health, `capabilities.back` (`unsupported` on iOS), iOS free-signing expiry (`signing.warning`), and exclusive lease state.
3. **Observe before acting**:
   - Prefer `agent-mobile observe --mode compact -i` (~90%+ token savings vs raw XML).
   - Use `--mode diff` for incremental polling on unchanged screens.
   - Escalate to `agent-mobile screenshot --som --max-width 720` when visual context or canvas/Flutter/WebView grounding is needed.
4. **Act with semantic locators, scoped refs, batch, or Code-First `exec`**:
   - Use semantic locators (`role:Button[name="Wi-Fi"]`, `text~="Search"`, `id:main`) or scoped refs (`@<snapshot_id>:e01`).
   - Use normalized coordinates (`--rx 0.83 --ry 0.078`) + `--verify-frame-change` for accessibility-shielded apps (WeChat/Flutter/games); inspect `agent-mobile learnings show <pkg>` first.
   - Use `agent-mobile open-url --url <uri>` for Deep-Link / Android intent shortcuts.
   - Combine multi-step sequences into `agent-mobile batch --stdin` or conditional workflows into `agent-mobile exec --code "..."` to keep a single session and lease.
5. **Verify, audit, and export deterministic workflows**:
   - Diff UI states cleanly with `agent-mobile diff-snapshot --before ... --after ...` (or MCP `mobile_diff_snapshots`).
   - Enforce deterministic postconditions via `agent-mobile assert-ui` (supports `text_exists`, `text_absent`, `id_exists`, `role_count_gte`, `bounds_within`, `package_equals`) or `mobile.assert_ui(...)` inside `exec`.
   - Audit Android logs via `agent-mobile logcat-audit --package <pkg>` for `FATAL EXCEPTION`, `ANR`, native `SIGSEGV`/`SIGABRT`, `OutOfMemoryError`, and `StrictMode` violations.
   - Compile recorded action traces into reusable JSON pipelines or deterministic Python replay scripts via `agent-mobile export-workflow --format <json|python>`.
6. **Respect safety & recovery states**:
   - If a human is using the phone, set `agent-mobile lease --manual` (automated writes fail closed with exit code `2` / `MANUAL_TAKEOVER`); clear with `--release` afterward.
   - If a mutating call returns `state: "NEEDS_REVIEW"`, **never retry blindly** — call `observe` first to verify whether the action landed.
   - Recover a single wedged device via `agent-mobile lease --recover` (scoped `adb -s <serial> reconnect` or per-UDID WDA runner kill; never run global `adb kill-server`).

## Hard Boundaries

- Keep payments, checkout submissions, authentication/2FA, lockscreen unlock, and iOS Developer Trust strictly user-controlled.
- Keep WDA bound strictly to `127.0.0.1` / `localhost`.
- Never commit device serials, UDIDs, signing assets, certificates, or private screenshots into Git.
