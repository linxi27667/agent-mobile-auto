# AGENTS.md

Repository instructions for AI coding agents working on `agent-mobile-auto`.

## Architecture & Invariants

1. **Explicit device targeting**: every command and adapter MUST require an explicit `(platform, device_id)` pair; never fall back to the first connected device.
2. **Scoped refs & pre-tap freshness**: bare refs without `snapshot_id` must be rejected (`INVALID_ARGS`). Mutating taps validate `snapshot_id`, `generation`, `lease_epoch`, foreground app, orientation, center shift (`<=24px`), and new overlay occlusion before dispatch.
3. **Exclusive lease & manual takeover**: all mutating CLI/MCP actions acquire `DeviceLease`. When `--manual` is active, automated writes must fail closed with `MANUAL_TAKEOVER` (exit code `2`) and bump `lease_epoch` to invalidate prior snapshots.
4. **Ambiguous timeouts**: post-dispatch network timeouts/disconnects return `state="NEEDS_REVIEW"` and bump snapshot generation — never auto-replay mutations.
5. **Loopback-only iOS WDA**: reject non-loopback WDA hosts; enforce port-to-UDID and iOS version fail-closed ownership checks (`PortOwnershipError`).
6. **Deterministic verification & zero leakage**: UI diffs (`diff_snapshots`), UI assertions (`evaluate_ui_assertions`), logcat audits (`audit_logcat`), and compiled workflow exports (`recorder.py`) must remain deterministic and offline-testable.
7. **Warm sessions & OEM IME safety**: prefer warm MCP / loopback daemon sessions (or `batch --receipt` / `exec`) over cold `u2.connect()` one-liners; never call `set_input_ime(True)` / `set_fastinput_ime(True)` silently on OEM ROMs (prefer `prefer_native_set_text` with clipboard paste fallback).
8. **Zero secrets/PII in Git**: never commit real serials, UDIDs, signing certificates, `.ipa`/`.apk` binaries, company names, local machine paths, or private screenshots (`tests/test_security_clean.py` enforces clean releases).

## Verification Gate

Run before every commit:

```bash
uv run ruff check src tests
uv run python -m pytest -v
```
