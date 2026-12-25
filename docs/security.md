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

## Task 16 verification

### 2026-12-25 isolated verification

This run used a dirty checkout based on `5968bec`, disposable test-session
namespaces and nested Hyprland 0.57.2. It did not use a clean guest or
a physical test seat. Older guest and packaged-unit results below are historical.

| Command inside `./scripts/test-session` | Exit | Observation |
| --- | ---: | --- |
| `-- uv run pytest tests/security/test_rt01_rt17.py -q` | 0 | 19 passed, including both regressions. No skipped cases. |
| `--timeout 600 -- ./scripts/test-security` | 1 × 6, then 0 twice | Both passes included 89 Python tests and all five Rust test binaries. Held drag and held Ctrl each passed 50/50 twice. Slowest checks were 0.466 s and 0.077 s on the first pass, 0.457 s and 0.094 s on the second. The fake provider received one approved crop per pass. |
| `-- uv run pytest tests/security/test_lock_crash.py -q` | 0 | Seven passed with simulated events. |
| `--timeout 120 -- ./scripts/test-session-reconnect` | 0 | Fresh compositor, explicit rebind and new sealed frame. |
| `--timeout 120 -- ./scripts/test-session-stale-target` | 0 | Focus change, virtual output removal and window closure cancelled approval. Both counts stayed at one. |
| `--timeout 120 -- ./scripts/test-session-stale-target --gtk` | 0 | Same outcomes with the GTK surface. |
| `--timeout 120 -- ./scripts/test-session-stale-target --disconnect` | 0 | Held drag cancelled. Independent click and typing passed. |
| `--timeout 600 -- ./scripts/test-agent-service` | 1, 0, 0 | Initial Firefox launch rejected as stale. Final launch 1485.99 ms with zero model calls. Emulated namespace check only. |
| `-- systemd-analyze verify config/skynetd.service` | 1 | Missing /usr/bin/skynetd. |
| `-- skynet doctor --services --report` | 1 | Missing installed skynet. The source module's separate `doctor --report` returned 0 with ok and redacted true. |

Four earlier aggregate security runs timed out on lowercase typing after
the first held drag. Two more stopped on a diagnostic check that compared
whole GTK allocations with the cropped window. A separate held-drag run
passed 50/50. The final harness checks the actual input points and requires
a different observed field value before every kill, so previous successful
typing cannot satisfy recovery. The original timing failure has no confirmed
root cause. No external sentinel change was reported. Reproducing these
tests requires the matching working-tree daemon, agent and lifecycle
harness. The evidence commit alone does not include those service changes.

**Task 15 privacy is BLOCKED.** The dummy worker set both core limits to
zero, verified dumpable 0, locked and released 8 MiB and refused the same
reservation at a 4096-byte soft limit. Budget 8 MiB per worker including
copies. Decline sensitive capture before copying data and hand off manually
on reservation failure, unknown swap encryption or missing dump protection.
Active swap could not be classified as encrypted. No deployed worker
attestation or crash artifact check ran. The [privacy procedure](threat-test-matrix.md#sensitive-mode-verification)
requires a disposable guest with running units, independent ten-minute
packet capture and file/syscall tracing including children. This environment
lacked those units, tcpdump and strace. Sealed frame checks alone cannot
exclude named image files, swap or crash artifacts.

**Task 16 deployment and live safety are BLOCKED.** No disposable Arch
snapshot, installed user services, model GPU, test logins, counting greeter,
suspend/wake console or physical two-display rig was available. The nested
tests cannot establish live lock, suspend, VT, restart, unplug, model death
or packaged agent disconnect behavior at the greeter. Packaged agent/model
egress and the installed broker's disabled state were not measured.

**Diagnostic entry point.** Task 16 uses `skynet doctor` for the original
`scripts/doctor` reference. The `pyproject.toml` entry point invokes
`skynet_agent.cli`, whose doctor subcommand calls `run_doctor` in
`agent/skynet_agent/doctor.py`. No separate wrapper is needed.

### Nested target and disconnect checks

**Reproduction prerequisites.** These results came from a working tree with
additional Task 16 changes. The test commit excludes the daemon's isolated
`--disable-logind` option, session event and disconnect handling, and
`scripts/test-lifecycle` helpers including `wait_fresh_observation`,
`propose_confirmation` and `wait_confirmation_layer`. A clean checkout of
that commit cannot reproduce these results. Use the matching daemon and
lifecycle harness together before running the commands below.

These checks use the existing lifecycle harness inside disposable Hyprland.
They run the native daemon with `--disable-logind`, which also disables the
daemon's model socket check. All input comes from independent test clients
or the nested daemon. The tests never request a transition on the host seat.

| Command | Final exit | Observation |
| --- | ---: | --- |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target` | 0 | Each disruption cancelled the pending click. A late approval file and a repeat proposal failed to release it. |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --gtk` | 0 twice | Verified the mapped GTK layer belonged to `skynet-overlay`. It disappeared on each disruption. |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --disconnect` | 0 | Closed the protocol client after a real press during a five-second drag. Observed `agent_disconnect` and an unsuccessful `injection_suspended` action result. Independent click and lowercase typing succeeded while the daemon remained paused. |

Two GTK fixtures with identical titles each registered one control click.
While confirmation was pending, the harness changed focus to the other
window, removed the focused HEADLESS output, then closed the target, each
with a new proposal. In both confirmation modes, the journal recorded the
corresponding pause reason and no dispatch. Both canvas counts stayed at one.
Context, frame and action requests returned `injection_suspended`. After the
first two disruptions, restoring focus left the daemon paused. Explicit
resume yielded a newer observation. The window closure case ended paused.

Earlier exit 1 runs exposed outer sandbox restrictions, fixture layout and
click calibration failures, and a stale proposal before the GTK closure test.
The fixtures now use separate nested workspaces and an interior canvas point.
Proposals wait for a new observation. No rejected proposal counts as a test
of an outstanding confirmation. The counters measure canvas presses only.
The disconnect uses a protocol client, and the GTK check measures dismissal.
Physical input, live greeter counters and loss of the packaged agent during
dispatch remain **UNVERIFIED**.

### Disposable VM runbook

**UNVERIFIED on a clean install.** Run only on a disposable test machine.

Start from a clean Arch snapshot with the pinned Hyprland build, a working
graphical seat, render node, model GPU and separate console. Use disposable
accounts and synthetic data. Install the package with its matching runtime.
Record `skynet doctor --json` and `skynet doctor --report` before configuring
the model and starting services. Record any initial socket warnings, apply
the reported fixes and repeat both commands with the services running.
Require exit 0 and verify that the report redacts sensitive data.

### Live crash and lock checks

**UNVERIFIED.** Use the disposable graphical seat above. Record the guest
build, compositor version, event timestamps and confirmation IDs with the
counters. A nested run cannot verify event ordering at a greeter.

Use two disposable graphical logins, a synthetic greeter with an input
counter and two counting windows. Calibrate each counter first. In separate
runs, lock, switch VT to the second login, suspend and wake, or log out
during a drag and again while awaiting approval. Verify cancellation within
one action and zero additional events at the greeter or second window.
Check that returning to the session never replays the original input.

Physical unplug requires a dedicated disposable machine with two physical
displays and a separate control console. Identify the target connector
with `hyprctl -j monitors`. Put the target on that display and the second
counting window on the other. Disconnect only the target display during
a pending approval and repeat during a drag. Verify connector loss,
pause, cancelled input and unchanged second-window counters. Reconnect
the display and verify that pending input stays cancelled.
