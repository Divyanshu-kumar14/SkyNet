# SkyNet Security Architecture & Known Gaps

This document summarizes the **implemented** security controls, systemd sandboxing, lock/crash fail-safe behavior, and **explicitly open gaps** as of 2026-12-22. See [SAFETY.md](../SAFETY.md) for the normative threat model and [threat-test-matrix.md](threat-test-matrix.md) for RT-01..RT-17 coverage.

## 1. Trust Boundaries

1. **Untrusted model output:** Both `llama-server` responses and AT-SPI trees are untrusted data. Models emit JSON/tool-call proposals constrained by compact GBNF (`agent/skynet_agent/models/gbnf.py`) and cannot invoke shell commands, arbitrary paths, or raw device ioctls.
2. **Daemon final gate (`skynetd`):** Enforces `SO_PEERCRED` same-UID peer checks, `0700` runtime/state dirs, `0600` Unix sockets, schema limits, deny-first policy, budgets, target freshness (`observation_seq`), and single-use confirmation capabilities.
3. **Confirmation surface:** Spawned with a preconnected fd (`--confirm-fd 3`) with no agent-accessible socket path. Live frame capture pauses during confirmation launch (`confirmation_starting`) and while pending (`injection_suspended()`) so stationary windows keep their approved `observation_seq`; any changed target identity invalidates the approval (`target_or_observation_changed`).

## 2. Session Continuity & Crash Matrix (`SessionGuard`)

`crates/skynetd/src/session_guard.rs` gates dispatch and resume on lock, suspend, VT, session ID, sticky pause reason, and target identity:

| Condition | Current Behavior | Verification |
| :--- | :--- | :--- |
| Session lock / unlock | Sticky pause (`session_locked`); unlock alone does **not** resume (`skynetd resume` required) | `crates/skynetd/tests/session_guard.rs`, `lifecycle.rs::lock_and_suspend_pause_and_require_explicit_resume` |
| System suspend | Sticky pause (`system_suspended`); requires explicit user ack | `session_guard.rs`, `lifecycle.rs::lock_and_suspend_pause_and_require_explicit_resume` |
| Agent disconnect mid-drag | Cancels execution immediately and releases all owned keys/buttons | `lifecycle.rs::agent_disconnect_mid_drag_cancels_execution_and_releases_connection` |
| Watchdog timeout | Pauses, cancels owned input, requires explicit resume | `lifecycle.rs::watchdog_timeout_pauses_cancels_input_and_explicit_resume_recovers` |
| Daemon `SIGKILL` / restart | Replays pre-dispatch journal record as `in_doubt`, restores budgets, requires authorized rebind | `lifecycle.rs::forced_kill_replays_pre_dispatch_record_as_in_doubt_after_restart`, `daemon_restart_restores_session_budget_and_requires_user_authorized_rebind` |
| Model server down | Structured/adapter routes do not require the VLM; visual actions fail closed with `model_unavailable` | `tests/security/test_lock_crash.py::test_model_server_down_blocks_visual_actions_but_allows_structured_route` |
| VT switch (logind) | `SessionGuard::set_active_vt` enforces sticky pause once fed a VT number, **but `main.rs` does not yet subscribe to `logind` VT-number changes** | Unit-tested only in `session_guard.rs`; **live logind subscriber still open** |

## 3. AT-SPI & Secret Redaction Rules

- Raw AT-SPI editable field **text values are never queried or sent** to models. Only `filled: Option<bool>` (from `org.a11y.atspi.Text.CharacterCount > 0`) is read for non-sensitive text roles (`entry`, `text`, `text box`, `document text`).
- Sensitive/password roles strip `name`, `actions`, and force `filled = None`; any sensitive role triggers immediate user handoff before calling the model.
- `for_cloud()` returns `[]` by default and omits `filled` and editable names even when opted in. `for_audit()` strips editable names and `filled`.
- `sk-` / token prefixes, private key blocks, and home-wide deletes (`/home/<user>`, `/home/<user>/*`, `rm -rf` on dangerous paths) are unconditionally denied in both Rust (`crates/protocol/src/policy.rs`) and Python (`agent/skynet_agent/policy.py`).

## 4. Systemd Service Hardening

Verified with `systemd-analyze verify` (`tests/security/test_lock_crash.py`):

- **`config/skynetd.service`:** `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateTmp=yes`, `PrivateDevices=yes`, `RestrictAddressFamilies=AF_UNIX`, `RestrictNamespaces=yes`, `LockPersonality=yes`, `MemoryDenyWriteExecute=yes`, `SystemCallFilter=@system-service`, `CapabilityBoundingSet=`, `UMask=0077`, `StateDirectory=skynet/daemon-journal` (`0700`). Only additional writable path is `%h/Pictures/SkyNet` for explicit user-requested screenshots.
- **`config/llama-server.service`:** `PrivateNetwork=yes`, `IPAddressDeny=any`, `RestrictAddressFamilies=AF_UNIX`, Unix socket `%t/skynet/llama.sock` only.
- **`config/skynet-agent-local.service`:** `PrivateNetwork=yes`, `IPAddressDeny=any`, `IPAddressAllow=localhost` (note: `PrivateNetwork=yes` is the hard boundary for unprivileged `--user` units where cgroup-bpf `IPAddressDeny` requires privileges).

`AF_UNIX` alone is **not** an Internet-isolation guarantee; network confinement relies on `PrivateNetwork=yes` in the model and agent units.

## 5. Explicitly Open Gaps (Do Not Claim Complete)

1. **`logind` VT-number subscriber** is not yet wired into `crates/skynetd/src/main.rs` (`spawn_lock_monitor` currently monitors Hyprland `lock`/`unlock`/`suspend` events only).
2. **VM/root-only Task 15 lanes** (outbound `tcpdump` egress capture, syscall frame-file audit, 50-trial forced-kill stress test, encrypted swap / core-dump audit) are **not** run by `./scripts/test-security`.
3. **Interactive confirmation surface** end-to-end test inside `scripts/test-session` (using the real GTK4 layer-shell binary rather than `input_actor.py`) remains open.
4. **Same-UID threat boundary:** A compromised process running as the same user can still request Wayland virtual input protocols directly; `skynetd` narrows model output damage, not same-UID local malware.
