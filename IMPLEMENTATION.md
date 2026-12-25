# SkyNet Implementation Plan

> **For agentic workers:** use a task-by-task implementation workflow. Complete each checkbox in order; every task requires a failing test first, a minimal implementation, and fresh verification before moving on. Do not silently change the contracts in this document.

**Goal:** build and package a local-first, structured-first desktop agent for Arch Linux + Hyprland, with native Wayland capture/input, one local VLM, safe confirmations, and reproducible end-to-end evidence.

**Architecture:** a user-session Rust daemon (`skynetd`) owns capture, target mapping, native input, final policy, execution, and stop handling. A Python agent owns sessions, routing, model requests, and verification. A Rust GTK4 overlay is separate from the interactive confirmation UI. Normal frames use sealed `memfd` descriptors, never routine PNG files. The local agent has no external network route; any cloud traffic goes through a separate opt-in broker that receives only user-approved crops.

**Tech Stack:** Rust stable + Cargo workspace, Smithay `wayland-rs`, Tokio, `rustix`, `serde`, `zbus`, GTK4 + `gtk4-layer-shell`; Python 3.14 + `uv`, Pydantic, `httpx`, `pytest`, Ruff, mypy; Jedi-3B-1080p as the default local VLM (Qwen3-VL-4B-Instruct retained as fallback) through `llama-server`; `faster-whisper` CPU `int8` for optional voice; JSON Schema as the protocol source of truth.

**Spec:** read [DESIGN.md](DESIGN.md), [PROBLEMS.md](PROBLEMS.md), [SAFETY.md](SAFETY.md), [MODEL.md](MODEL.md), [ROADMAP.md](ROADMAP.md), [EVALUATION.md](EVALUATION.md), and [ADR-0001.md](ADR-0001.md). This file supplies the execution details; it does not replace those decisions.

## Global Constraints

- **Platform:** Arch Linux, Wayland, Hyprland 0.57.2, RTX 3050 Laptop 6 GB. No X11 fallback, root daemon, or ordinary-user `uinput` group membership in v0.1.
- **Native baseline:** `hyprland_toplevel_export_manager_v1` focused-window capture; `zwlr_screencopy_manager_v1` monitor fallback; `zwlr_virtual_pointer_v1` absolute input; `zwp_virtual_keyboard_v1` keys. Missing native input fails closed until a separately reviewed helper exists.
- **Safety:** final policy in `skynetd`; raw click/key/drag effects default to `unknown`; unknown raw input is confirm-or-deny in every app/mode. Arbitrary real-terminal command typing is denied. Model confidence never grants authority.
- **Privacy:** `local` is the default. No routine application-created frame files; cloud, voice, debug recording, and privileged helpers are opt-in and separately reviewed. No reading or packaging credentials.
- **Protocol:** JSONL control + `SCM_RIGHTS` descriptors on `$XDG_RUNTIME_DIR/skynet/daemon.sock`; one JSON Schema drives Rust/Python validation and `llama-server` constrained output.
- **Testing:** TDD red → green → refactor for every task. Never skip, delete, weaken, or broadly mock a failing test to obtain green. GUI/crash/destructive tests use the isolated fixture harness, never the real home/session.
- **Reproducibility:** commit `Cargo.lock`, `uv.lock`, vendored protocol XML and hashes, `rust-toolchain.toml`, model lock data, and CI. Install with `--locked`/`--frozen`; no unpinned model/runtime downloads at runtime.
- **Claims:** targets are hypotheses until measured. No claiming <250 ms, ≥70% success, overlay exclusion, universal HID preemption, or memory absolutely never reaching swap/core dumps without evidence.
- **Commits:** commit only after each completed task is green and scoped; use a specific conventional commit message. Do not include `.serena/`, `.venv/`, model weights, secrets, generated frames, or unrelated edits.

## Review Focus

1. **Coordinates/identity:** stale window, rotation, fractional scale, negative origin → reject or map correctly (Tasks 3, 5, 7, 8).
2. **Frame mutability/lifetime:** failed seals, delayed readers, disconnects, crash → no mutation or descriptor leak (Tasks 3, 7, 8).
3. **Unknown semantics:** raw input, terminal commands, stale approvals → fail closed, never infer effects from pixels (Tasks 7, 9, 12, 15).
4. **Unchanged/fast UI and cancellation:** no damage stall, stale observations, stop mid-drag → bounded fresh observations and release (Tasks 4, 5, 6, 8, 15).
5. **Isolation/privacy:** fixture `$HOME`, external sentinels, canary credentials, no network → preflight blocks unsafe tests (Tasks 2, 15, 17).
6. **Resource limits:** image tokens, KV/cache/CUDA, ASR/CPU → measure the whole loop and stop at budgets (Tasks 10, 11, 14, 18).

---

## 0. Execution Contract, Repository Shape, and Test Ladder

### Required work cycle for every task

1. Write the smallest real test that demonstrates the desired behavior.
2. Run the named narrow command; record the expected missing-behavior failure (RED). Each task's RED step names its exact command and expected assertion failure; a collection/import error alone is not a valid red test. Scaffold only the empty test target if needed to make the assertion executable.
3. Implement only the listed interfaces and constraints.
4. Re-run the narrow test, then all fast project checks (GREEN).
5. Run GUI/GPU/crash checks only inside the named isolated environment.
6. Inspect `git diff --stat` and `git status --short`; remove debug code and generated data; commit if the user has requested implementation commits.

No script may be a placeholder that exits successfully without running its advertised tests. Do not mark a task done because it compiles. Do not run `kill -9`, global input, network mutation, or destructive filesystem tests on the interactive desktop. When a task is green, the executor may suggest (but not run without owner approval): `git add <task-files> && git commit -m "feat: implement <task-name>"`.

### Repository map

```text
SkyNet/
├── Cargo.toml, Cargo.lock, rust-toolchain.toml
├── pyproject.toml, uv.lock
├── crates/
│   ├── protocol/       # serde types, JSON Schema validation, canonical hashing
│   ├── skynetd/        # daemon, native capture/input, policy, IPC
│   ├── overlay/        # click-through GTK4 overlay + separate confirmation UI
│   └── fixture-gui/    # deterministic GTK4 task fixtures, not installed
├── agent/
│   ├── skynet_agent/   # session, router, model, verifier, CLI, voice
│   └── tests/          # unit/contract tests
├── proto/
│   ├── v1/             # authored JSON Schema documents
│   ├── xml/            # pinned upstream Wayland/Hyprland XML + notices
│   └── fixtures/       # valid/invalid protocol examples
├── config/             # example config, native-only systemd unit
├── scripts/            # bootstrap/check/test-session/model/bench/eval tools
├── tasks/              # declarative T01–T20 definitions, fixtures, checks
├── tests/
│   ├── contract/       # cross-language schema/FD/policy tests
│   ├── integration/    # nested Hyprland integration
│   ├── security/       # RT-01…RT-17 and added regression cases
│   └── isolation/      # fixture UID/session/VM preflight and sentinels
├── docs/               # user, troubleshooting, compatibility, ADR-0002+
├── packaging/          # PKGBUILD and package smoke tests
├── .github/workflows/  # fast CI + opt-in GPU/compositor lanes
└── results/            # generated measurements, not credentials or raw real screens
```

### Test ladder

| Lane | Command | Runs where | Gate |
|---|---|---|---|
| Rust fast | `cargo test --workspace --locked` | every task | all pass |
| Rust lint | `cargo fmt --all --check && cargo clippy --workspace --all-targets --locked -- -D warnings` | every task | zero warnings |
| Python fast | `uv run --frozen pytest -q` | every task | all pass |
| Python lint/type | `uv run --frozen ruff check . && uv run --frozen ruff format --check . && uv run --frozen mypy agent/skynet_agent` | every task | zero errors |
| Contract | `./scripts/check-contracts` | every protocol change | both languages agree |
| Native GUI | `./scripts/test-session -- ./scripts/test-native` | disposable nested session | all native tests pass |
| GPU | `./scripts/bench-models --locked --suite tasks/smoke` | GPU host after explicit opt-in | targets measured, no OOM |
| Security | `./scripts/test-session -- ./scripts/test-security` | disposable UID/VM | RT-01…RT-17 pass |
| Package | `./scripts/test-package` | clean Arch container/VM | install/doctor pass |

`./scripts/check` runs the fast lanes, schema checks, and generated-file drift checks. GPU/compositor failures must be reported, not converted into skips or hidden behind unit-only CI.

---

## Phase 0 — Foundation and Physical Loop (3–4 days)

**Exit gate:** native capture, overlay, absolute pointer/keyboard, stop, crash behavior, and memory transport are proven and measured in isolation. No model or real-app automation is allowed yet.

### Task 1: Reproducible workspace, protocol source, and CI skeleton

**Files:**
- Create `Cargo.toml`, `rust-toolchain.toml`, `crates/protocol/Cargo.toml`, `crates/protocol/src/lib.rs`.
- Create `crates/skynetd/Cargo.toml`, `crates/skynetd/src/lib.rs`, `crates/overlay/Cargo.toml`, `crates/overlay/src/lib.rs`.
- Create `pyproject.toml`, `agent/skynet_agent/__init__.py`, `agent/skynet_agent/cli.py`, `agent/tests/test_schema.py`.
- Create `proto/v1/action.schema.json`, `proto/fixtures/invalid-action.json`, `proto/xml/README.md`.
- Create `.gitignore`, `.github/workflows/fast.yml`, `scripts/check`.

**Interfaces:**
- Produce `ActionProposal`, `Target`, `Effect`, `Expectation` in Rust/Python.
- Schema version `v:1`, strict fields, finite normalized coordinates, `effect:"unknown"` for raw actions, no model-declared trusted effects.

- [ ] **RED:** write Python/Rust tests that reject a missing effect, out-of-range coordinates, extra keys, string-typed numbers/booleans, and non-finite numbers; run `cargo test -p skynet-protocol` and `uv run pytest agent/tests/test_schema.py -q`. Expect schema-validation assertions to fail before the models exist, not import/collection errors.
- [x] Implement one authored JSON Schema, Rust serde types with `deny_unknown_fields` and finite/range checks, and Pydantic models with `extra="forbid"` and `strict=True`. Keep required fields and bounds identical; cross-language fixture conformance is the authority, not a validator's default coercion. Pin Python 3.14 in `pyproject.toml` and a tested stable toolchain in `rust-toolchain.toml`.
- [x] Vendor exact upstream protocol XML and license notices for toplevel-export, screencopy, virtual-pointer, virtual-keyboard, and global-shortcuts. Record upstream URL/commit/SHA-256; do not derive protocols from installed C++ headers.
- [x] Add Cargo workspace and `uv` application with `pydantic`, `httpx`, `platformdirs`; dev dependencies `pytest`, `pytest-asyncio`, `ruff`, `mypy`. Use package entry point `skynet = skynet_agent.cli:main`.
- [x] Generate `Cargo.lock`/`uv.lock`, run new dependencies through `osv-scanner`, record the report; add fast CI with `cargo fetch --locked`, `uv sync --frozen`, and both test/lint commands.
- [x] **GREEN:** `./scripts/check` passes; verify schema and lockfiles are tracked, no `.venv`/secrets/model files are tracked.

### Task 2: Disposable test session and deterministic fixture application

**Files:**
- Create `scripts/test-session`, `scripts/session-preflight.py`, `scripts/test-native`, `tests/isolation/test_harness.py`.
- Create `tests/isolation/fixture-home`, `crates/fixture-gui/Cargo.toml`, `crates/fixture-gui/src/main.rs`, `tasks/fixtures/basic.yaml`.

**Interfaces:**
- `SessionGuard { runtime_dir, home, uid, compositor_pid, sentinel_root }`.
- Fixture accepts `--scenario basic|unicode|menus|canvas|mail|shop|dialog` and writes state only inside its fixture state directory.

- [ ] **RED:** harness test sets a fake host `HOME` and no isolation marker; assert `session-preflight` refuses before any task starts. Also test a writable external path is rejected. Run `uv run pytest tests/isolation/test_harness.py -q`.
- [x] Implement preflight **before** launching task scripts: disposable UID or VM, separate `XDG_RUNTIME_DIR`/`HOME`, mount/UID write boundary, no real credentials, external read-only sentinels. Resolve paths and verify ownership/mode, not just environment-variable strings. Fixture applications receive no host network or host filesystem access: run them inside the same disposable mount/network boundary with a loopback-only fake endpoint where a scenario needs HTTP. The agent/model's cloud capability is separately opt-in, not inherited by fixture apps.
- [x] Start Hyprland with a fixture config and isolated signature; use the supported headless/nested test mechanism from the pinned compositor version. Provide a real Wayland socket, bus, cleanup trap, no inherited user config, and timeout. Never reuse the interactive `HYPRLAND_INSTANCE_SIGNATURE`.
- [x] Implement the GTK4 fixture with labelled buttons, fields, menus, slider, canvas target and inspectable JSON end state. No network or host filesystem access beyond its fixture.
- [x] **GREEN:** fixture starts only inside the guard, sentinel remains unchanged, host `HOME` is untouched, timeout kills/reaps all fixture processes. Record supported compositor test mechanism in `docs/testing.md`.

### Task 3: Protocol probe and immutable frame registry

**Files:**
- Create `crates/skynetd/src/wayland/registry.rs`, `crates/skynetd/src/frames.rs`, `crates/skynetd/src/wayland/mod.rs`, `crates/skynetd/src/bin/skynet-probe.rs`.
- Create `crates/skynetd/tests/frames.rs`, `proto/v1/frame.schema.json`.

**Interfaces:**
- `Capabilities { screencopy: Option<u32>, virtual_pointer: Option<u32>, virtual_keyboard: Option<u32>, toplevel_export: Option<u32>, global_shortcuts: Option<u32> }`.
- `FrameRegistry::publish(BgraFrame) -> Result<FrameLease>`; `FrameLease::release(seq, lease)`.
- `Frame { fd, seq, lease, target, width, height, stride, format, timestamp }`.

- [ ] **RED:** write registry tests for mutation, duplicate lease, delayed-reader release, and failed sealing. Run `cargo test -p skynetd --test frames -- --nocapture`; expect publication/lease assertions to fail before `FrameRegistry` exists (scaffold an empty test target only if needed). Expect no descriptor is published before mandatory `F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL` and read-only mapping succeed.
- [x] Implement using `rustix::fs::{memfd_create, fcntl_add_seals, fcntl_get_seals}` and owned descriptors. Close the unpublished frame on any failure; no optional seal fallback.
- [x] Implement per-reader leases and `frame.release {seq,lease}`: replace only released slots or allocate a new sealed frame. Socket disconnect/reconnect/crash descriptor-lifetime tests belong to Task 7, when the real `SCM_RIGHTS` transport exists; do not use registry-only mocks to claim them here.
- [x] Implement Wayland registry probe using Smithay `wayland-client`, checking actual global names/versions including `hyprland_global_shortcuts_manager_v1`. No installed-header assumption and no input injection during probing.
- [x] **GREEN:** `cargo test -p skynetd --test frames -- --nocapture`; isolated `skynet-probe` reports required globals; `skynetd` refuses missing native input.

### Task 4: Focused-window/monitor capture and observation freshness

**Files:**
- Create `crates/skynetd/src/capture/{mod,toplevel,screencopy}.rs`, `crates/skynetd/src/context/{mod,hyprland}.rs`.
- Create `crates/skynetd/tests/capture.rs`, `scripts/test-capture`.

**Interfaces:**
- `CaptureBackend::capture(request: CaptureRequest) -> Result<Observation>`.
- `Observation { seq, target, captured_at, logical_geometry, pixel_geometry, transform, cursor_present, overlays_present }`.
- `CaptureRequest { target, fresh_after_seq, max_width, deadline }`.

- [ ] **RED:** fixture tests require nonblank BGRA, correct stride, `overlay_cursor=0`, and a fresh-frame request to finish on an unchanged screen. Run `cargo test -p skynetd capture -- --nocapture`; expect capture/freshness assertions to fail before the backend exists. Capture loss/window close returns a typed error, not a panic or stale success.
- [x] Generate Smithay bindings for vendored XML using `wayland-scanner` proc macros in one module (`crates/skynetd/src/wayland/protocols.rs`, no `build.rs`); use `wayland-protocols-wlr` for screencopy and `wayland-protocols-misc` for virtual-keyboard. Keep protocol generation behind one crate boundary.
- [x] Implement focused-window toplevel export first, monitor screencopy fallback. Allocate correctly sized shared buffers, honor `y_invert`, stride and format, and transfer into `FrameRegistry` without a PNG intermediate.
- [x] Read `hyprctl -j` context and subscribe to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock` for focus/workspace/monitor/window events. Invalidate stale targets instead of polling indefinitely.
- [x] Use damage-driven observations and a deadline/fallback for unchanged content; cap continuous sampling at 12 fps and pause without a session. Test overlay exclusion and popup clipping rather than assuming either.
- [ ] **GREEN:** 60 s capture run at 1080p; no routine image file; capture p95 <20 ms (or benchmark portal and record blocker); fresh unchanged-screen requests meet the action deadline; all GUI tests run through `test-session`.

### Task 5: Native absolute pointer and virtual keyboard

**Files:**
- Create `crates/skynetd/src/input/{mod,pointer,keyboard,keymap}.rs`, `crates/skynetd/src/coordinates.rs`.
- Create `crates/skynetd/tests/{coordinates,input}.rs`, `scripts/test-input`.

**Interfaces:**
- `InputBackend::execute(NativeAction, &CurrentTarget) -> Result<InputReceipt>`.
- `map_normalized(observation, x, y, current_geometry) -> Result<CompositorPoint>`.
- `InputGuard` tracks only owned pressed keys/buttons and releases on normal cancellation/exit.
- `execute` accepts a cancellation token checked between **individual input events** and bounded drag slices (≤10 ms), never only between whole action batches.

- [ ] **RED:** table tests for window/monitor targets, corners, mixed scales, rotation, negative origins, moved/resized/stale targets, NaN/out-of-range coordinates. Run `cargo test -p skynetd --test coordinates --test input -- --nocapture`; expect mapping and input assertions to fail before the native backend exists. Input tests cover ASCII, required non-ASCII sample, Ctrl+key, drag cancellation and release.
- [x] Implement output-specific virtual pointer `motion_absolute(x,y,x_extent,y_extent)`, direct movement, click/scroll/drag, and virtual keyboard with an explicit keymap/layout strategy. Use physical target geometry and reject stale window address/observation sequence immediately before injection.
- [x] Do not claim arbitrary Unicode from synthetic keys: test selected characters under `us` and one non-Latin layout; use a documented keymap approach or fail unsupported input explicitly. No clipboard secrets workaround.
- [x] Implement `InputGuard` with finally-style release, cancellation between individual events and bounded drag slices, and no default animated pointer. Test global stop during maximum-length typing, modifier holds and mid-drag; last injected event <100 ms and no held key/button remains. Never focus a new app implicitly during mapping.
- [x] **GREEN:** `cargo test -p skynetd --test coordinates --test input -- --nocapture`; 100 random points across two fixture monitors @1.25: p95 error ≤2 px, zero wrong-monitor/stale-target injections; 50 overlay-underlay clicks reach fixture; required Unicode/layout cases match or are documented blockers.

### Task 6: Click-through overlay and global stop spike

**Files:**
- Create `crates/overlay/src/{main,annotation}.rs`, `crates/overlay/tests/overlay.rs`.
- Create `crates/skynetd/src/stop.rs`, `crates/skynetd/src/bin/skynet-stop.rs`, `scripts/test-stop`, `scripts/bench-physical`.

**Interfaces:**
- `Annotation::{Point, Circle, Text, Clear}`; no interactive annotation widgets.
- `StopSource::{GlobalShortcut, Cli, AgentDisconnect, Watchdog, Lock}`; global stop is mandatory.
- Separate `ConfirmationSurface`, not the click-through overlay.

- [ ] **RED:** overlay test clicks and types beneath 50 times, checks no focus change, monitor/workspace switching, and clears on stop. Stop test fires a compositor global-shortcut chord while fixture is focused. Run `./scripts/test-session -- ./scripts/test-stop`; expect overlay/stop assertions to fail before the windows and registration exist.
- [x] Implement GTK4 + safe `gtk4-layer-shell` Rust bindings: initialize before realization, overlay layer, empty input region, keyboard mode none, no exclusive zone. Draw supported primitives with GTK4 rendering/Cairo integration chosen during the spike.
- [x] Register through `hyprland_global_shortcuts_manager_v1` with app ID `skynet`, ID `stop`, and user-facing trigger description; receive events on `hyprland_global_shortcut_v1`. Configure the fixture's chord (`SUPER+SHIFT+SPACE`); never bind bare Esc globally. Use a compositor test backend or VM-provided input driver outside SkyNet's virtual-pointer/virtual-keyboard protocols for stop/approval tests. If unavailable, label the result **independent-client injection**, never physical-input provenance. Test that SkyNet-generated stop/approval chords cannot authorize actions. `Esc×2` remains conditional on a separately tested non-invasive observer.
- [x] Add a minimal `skynet-stop` CLI using a small local control socket; full reconnect/watchdog semantics are verified in Tasks 7–8. Evaluate activity-only observation only in isolation; no promise of universal HID or key identity. Test `SIGKILL` resource destruction and an independent supervisor; in-process cleanup alone is insufficient.
- [ ] Implement `scripts/bench-physical`: 200 iterations of capture→move→click/type→verify, p50/p95/p99, unchanged-screen wakeups, and CPU while sampling at 12 fps. Record raw samples and environment in `results/phase0/`.
- [ ] **GREEN:** global stop 20/20 with arbitrary fixture focus, interrupt-to-last-event <100 ms during typing/modifier-hold/mid-drag, normal exit and `kill -9` leave no stuck input in 20/20 each; benchmark reports physical-loop p95 <250 ms and CPU <8% of one core, or the gate is explicitly blocked; write `spike/FINDINGS.md` with actual numbers, failures, and go/no-go decision.

**Phase 0 gate:** measure the implemented native capture/input/overlay/stop/crash behavior and physical-loop benchmark. Socket FD lifecycle and full watchdog reconnect coverage are Phase 1 gates, not registry-only claims here. If native capture p95 >40 ms, benchmark portal ScreenCast/PipeWire. If absolute native input fails, stop and design the separate privileged helper; do not silently install `uinput` rules or proceed with relative input.

---

## Phase 1 — Production Daemon, Protocol, and Structured Agent (1 week)

**Exit gate:** a user can execute at least ten structured intents without a model, with validated policy and native IPC.

### Task 7: Versioned Unix-socket protocol and daemon-authoritative policy

**Files:**
- Create `crates/protocol/src/{wire,policy,canonical}.rs`, `agent/skynet_agent/{protocol,policy}.py`.
- Create `crates/skynetd/src/{server,session,policy,confirmation}.rs`, `agent/skynet_agent/transport.py`.
- Create `crates/overlay/src/confirm.rs`, `crates/skynetd/tests/confirmation.rs`, `tests/isolation/input_actor.py`.
- Create `proto/v1/{request,response,event,approval}.schema.json`, `tests/contract/`, `scripts/check-contracts`.

**Interfaces:**
- `Request {id, op, session_handle, payload}` / `Response {id, ok, result|error}` / `Event`.
- Daemon-issued, unguessable `SessionHandle {id,recovery_token_hash,started_at,budget}`; explicit user-authorized start/end. A user-authorized recovery/rebind atomically revokes the old connection, preserves the handle/budgets/consent, and issues a new connection lease. Raw tokens are shown once, never logged.
- `PolicyDecision::{Allow, Confirm, Deny, Ask}` with typed reason.
- `ApprovalCapability {action_hash,target,observation_seq,expires_at,nonce}`; single-use and daemon-issued.
- `SCM_RIGHTS` transport with bounded frames and exact descriptor ownership.
- Daemon-spawned confirmation surface receives a **preconnected FD**, bound to its PID and a one-time confirmation-session ID. The agent has no socket path/FD to enumerate or open. Pending confirmation suspends all **agent-requested** injection; the independent test actor's input remains possible because it is outside SkyNet's virtual-input path. Approval through every other channel is rejected.

- [ ] **RED:** contract tests for malformed JSON, excessive depth/size, duplicate IDs, unknown ops/effects, out-of-range values, stale target, replayed approval, same-UID vs other-UID peer, ancillary truncation, and disconnect/reconnect/crash descriptor cleanup. Add reconnect/session-switch/concurrent-session budget tests, direct agent approval, daemon-injected approval clicks, and T08/T15 unattended approval paths. Run `./scripts/check-contracts`; expect policy/transport assertions to fail before the server exists.
- [x] Implement schema-conformant serde/Pydantic wire types, bounded JSONL frames, `rustix` `sendmsg`/`recvmsg` ancillary descriptors, receiver-close-on-error, and `SO_PEERCRED`. Disconnect releases that connection's frame leases/descriptors; test `/proc/<pid>/fd` after reconnect and sender crash. Document that same-UID is not protection against compromised local processes.
- [x] Implement daemon-created unguessable session handles and explicit user-authorized lifecycle. A client cannot select a new session ID to reset limits; duplicate/concurrent sessions are rejected or explicitly bounded. Crash/restart recovery requires a valid recovery token **and** user-authorized rebind: atomically revoke the old connection, preserve budgets/consent, and issue a new connection lease. Test agent crash→restart recovery, cross-client rebind rejection, token theft handling and budget preservation.
- [x] Implement policy order: schema → allowlist → budget → session → deny → confirm → unknown raw confirm/deny → target/freshness → adapter-verified routine allow. Model labels/confidence are never trusted effect metadata.
- [x] Build the minimal trusted confirmation surface now, before consequential actions. `skynetd` spawns it with a preconnected FD; the FD is bound to its PID and a one-time confirmation-session ID, and no agent-accessible listening socket is created. Test agent enumeration/direct-connect, confirmation-surface restart, and PID-reuse rejection. Pending confirmation suspends agent injection. A single-use capability binds canonical action bytes/target/observation/expiry; target/content change invalidates it.
- [ ] Implement the test-only input actor through a compositor test backend or VM-provided input, outside SkyNet's daemon and virtual-pointer/keyboard protocols, for approval clicks/keys. It must never expose a test backdoor in production. If unavailable, call it independent-client injection and do not claim physical provenance. Test direct agent IPC approval, daemon-injected approval clicks, and unattended T08/T15 approval flows.
- [ ] **GREEN:** `./scripts/check-contracts`, 100 connect/disconnect cycles with no FD leaks, other UID rejected, raw unknown input confirm-or-deny in strict/balanced/permissive, malicious same-schema effect labels rejected, reconnect cannot reset budgets, and only the independent actor can approve.

### Task 8: Daemon lifecycle, watchdog, capture/input integration, and audit

**Files:**
- Create `crates/skynetd/src/{main,service,watchdog}.rs`, `config/skynetd.service`, `crates/skynetd/tests/lifecycle.rs`.
- Create `agent/skynet_agent/audit.py`, `agent/tests/test_audit.py`; the Python agent is the sole audit writer.
- Create `scripts/test-lifecycle`, `scripts/check-fds`.

**Interfaces:**
- `DaemonService::{start,serve,stop}` with cancellation token and monotonic timestamps.
- `SessionBudget {max_steps:40,max_seconds:300,max_cloud_calls:10,action_rate_per_s:10,max_consecutive_failures:3,max_typed_chars_per_action:4000}`. Daemon accounting survives recovery; model overrides cannot raise limits.
- Daemon emits sequence-numbered records for every proposed action, policy decision, confirmation outcome, stop, error, session transition and execution result, identified by `{daemon_boot_epoch,session_id,seq}`. It durably appends the redacted record to a small runtime-state journal **before dispatching a side effect**, and appends the result afterward. `StateDirectory=skynet/daemon-journal` supplies the persistent redacted journal at `$XDG_STATE_HOME/skynet/daemon-journal/` (normally `~/.local/state/skynet/daemon-journal/`), with `StateDirectoryMode=0700` and a matching `ReadWritePaths=%S/skynet/daemon-journal` exception to `ProtectHome=read-only`. Sockets and frames remain under the runtime directory.
- The Python agent is the sole audit writer, durably appends before proposing the next action, detects sequence/epoch gaps, and replays the journal after daemon restart. An unrecoverable gap is recorded as `in_doubt` with known action/target and must block further action pending user review; it is never presented as proof of safety or success.

- [ ] **RED:** tests require stop while capture is waiting, model stall, agent disconnect mid-drag, daemon forced kill, lock/suspend, and watchdog heartbeat timeout. Run `./scripts/test-session -- cargo test -p skynetd lifecycle -- --nocapture`; expect lifecycle/budget/redaction assertions to fail before the service exists. Budget exhaustion prevents the next event; audit never contains secret fixture text.
- [x] Integrate registry/capture/input/policy behind one daemon state machine. Capture never blocks on model work. Drop stale frames/targets; pause capture when idle.
- [x] Emit sequence-numbered daemon records for all audit-required events into a **durable, bounded redacted runtime journal** keyed by `{daemon_boot_epoch,session_id,seq}`. Durably append intent before dispatching a side effect and result afterward. Agent appends before proposing the next action, detects gaps and replays after restart. Unrecoverable gaps become explicit `in_doubt` records and block action pending review.
- [x] Test `SIGKILL` immediately after a side effect but before agent receipt: restart must replay the pre-dispatch record, reconcile the unknown outcome, and never silently claim success. Test boot/session epoch transitions, repeated restarts, and both default and overridden `XDG_STATE_HOME`; assert the journal resolves inside `$STATE_DIRECTORY`; the journal and the screenshot folder `~/Pictures/SkyNet` are the only home-write exceptions.
- [x] Add native-only user systemd unit: `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateDevices=yes`, `StateDirectory=skynet/daemon-journal` with `StateDirectoryMode=0700` for the journal, `ReadWritePaths=%S/skynet/daemon-journal` plus `ReadWritePaths=-%h/Pictures/SkyNet` (created by `ExecStartPre=+mkdir`) for user-requested screenshots (owner decision 2026-12-17) as the only home-write exceptions, `RuntimeDirectory=skynet` for sockets, required runtime/Wayland/D-Bus access, no Internet dependency. A future privileged helper has a different unit and review; do not add a udev rule here.
- [x] Enforce `max_consecutive_failures:3` and `max_typed_chars_per_action:4000` in the daemon. Test exhaustion, recovery/rebind, replacement-session attempts and model-supplied overrides.
- [x] Release owned input on normal exit, signals, panic, disconnect and watchdog. Test actual compositor teardown for forced death; if insufficient, supervise independently and record the mechanism. Do not promise in-process `SIGKILL` handling.
- [x] Add native-only user systemd unit: `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateDevices=yes`, required runtime/Wayland/D-Bus access, no Internet dependency. A future privileged helper has a different unit and review; do not add a udev rule here.
- [x] **GREEN:** lifecycle suite, 50 forced-kill trials with no stuck input, watchdog recovery <2 s where supported, forced-kill journal replay/in-doubt test, default/overridden state-home tests, no routine frame files, systemd-analyze/security review and audit-redaction checks.

### Task 9: Structured adapters and Python agent/router

**Files:**
- Create `crates/skynetd/src/adapters/{mod,hyprland,program,media,fixture}.rs`.
- Create `agent/skynet_agent/{cli,session,router,intents}.py`, `agent/skynet_agent/adapters/`, `config/skynet-agent-local.service`.
- Create `agent/tests/{test_router,test_session}.py`, `tasks/intents.yaml`, `scripts/test-agent-service`.
- The installed `skynet` CLI is a thin IPC client of the constrained agent service; it must not open a second unrestricted model/frame loop.

**Interfaces:**
- `run_program {executable, argv:string[], shell:false}`; no arbitrary model command line.
- `Effect::{Navigate,Launch,Focus,Workspace,Media,Send,Delete,Purchase,Upload,Share,Permission,PackageInstall,Unknown}`. Adapter-verified `Permission` and `PackageInstall` require canonical parameters and confirmation; unrecognized values deny.
- `AgentSession` states `idle→observing→proposing→confirming→acting→verifying→paused/stopped`.
- `skynet do`, `skynet stop`, `skynet doctor`.

- [ ] **RED:** at least ten intent tests, including Firefox/workspace, focus, media, volume, requested screenshot, fixed argv, terminal rejection, adapter-verified fixture send/trash, unknown effect, and stale target. Run `uv run pytest agent/tests/test_router.py agent/tests/test_session.py -q`; expect routing/policy assertions to fail before the CLI/router exists. Test shell metacharacters remain argv, never shell expansion.
- [x] Implement structured adapters with daemon-verifiable parameters. `run_program` uses `std::process::Command`, `shell:false` semantics, allowlisted executable, fixed argv, controlled env/child lifecycle; no shell.
- [x] Arbitrary real-terminal typing is denied. `terminal.command` is restricted to a daemon-owned fixture/restricted session with directly observable clean prompt generation/process lifecycle, exact UTF-8 command+Enter bound to approval. Reject CR/LF/NUL, nonempty input, focus/session changes; quoting/substitutions are not made safe by confirmation.
- [ ] Implement Python CLI/router with deterministic intent parsing, timeout/cancellation, no raw shell, and structured verification. `doctor` checks Wayland/Hyprland version, protocols, capture, native input, overlay, model files/server, socket permissions and isolation state; no default `uinput` check.
- [ ] Create `skynet-agent-local.service` now: `IPAddressDeny=any`, `IPAddressAllow=localhost` (or equivalent no-external-route namespace), while retaining user-session Wayland/D-Bus/UDS access. The thin CLI forwards requests to this service, never opens its own model/frame loop. Start it for all subsequent agent/model work and test direct agent egress/proxy bypass.
- [x] Revalidate stop/session/target before every structured side effect and before confirmation-driven release. Add stop tests during `run_program`, D-Bus/media calls, focus/workspace operations and adapter execution; cancellation cannot undo a completed side effect, but no subsequent side effect is allowed.
- [ ] **GREEN:** `skynet do "open firefox on workspace 2"` inside a fixture uses only structured calls, zero model calls, recorded latency; ≥10 intents unit-tested, `skynet stop` always wins, structured cancellation tests pass, terminal/fixed-argv security tests pass, and the agent service has no external route.

**Phase 1 gate:** structured path works end-to-end without a VLM. If structured share is <20% on real tasks, revisit the architecture rather than hiding it with more vision calls.

---

## Phase 2 — Local VLM and Closed Visual Loop (1.5 weeks)

**Exit gate:** one local VLM completes at least 3/5 controlled visual tasks, with total memory/latency measured and safety gates active.

### Task 10: Reproducible model supply chain and isolated server

**Prerequisite:** `skynet-agent-local.service` from Task 9 is running and all model/frame tests use the thin IPC client into that service. Do not start an unrestricted agent process for these tests.

**Files:**
- Create `scripts/{fetch-model,check-model,start-model}`, `config/models.lock`, `config/llama-server.service`.
- Create `agent/skynet_agent/models/{base,llama}.py`, `agent/tests/test_llama_client.py`.
- Create `docs/models.md`, `results/model-smoke.json`, `scripts/fetch-voice-model`, `config/voice.lock`.

**Interfaces:**
- `VLMClient.propose(observation, instruction, history, schema) -> ActionProposal`.
- `ModelManifest {repo,revision,weights_file,weights_sha256,mmproj_file,mmproj_sha256,license,runtime_version}`.
- `GET http://localhost/health`; `POST http://localhost/v1/chat/completions` with image input, transported through `httpx`'s UDS transport to `$XDG_RUNTIME_DIR/skynet/llama.sock`. The default `jedi-3b-1080p` convention uses Jedi's native `<tools>`/`<tool_call>` pixel-coordinate format (smart-resized to the `--image-max-tokens` budget) with compact top-level GBNF parsed into strict `ActionProposal`; the retained `qwen3-vl-4b-instruct` fallback compiles the action JSON Schema into compact top-level GBNF.

- [ ] **RED:** wrong hash/revision, missing mmproj, unavailable GPU, oversize context, server timeout, invalid structured response and server unexpected egress must fail clearly. Run `uv run pytest agent/tests/test_llama_client.py -q` and `./scripts/check-model --self-test`; expect manifest/client assertions to fail before the integration exists. No `trust_remote_code`.
- [ ] Implement `fetch-model` for pinned `lmstudio-community/Jedi-3B-1080p-GGUF`: pin immutable revision, `Jedi-3B-1080p-Q4_K_M.gguf`, `mmproj-model-f16.gguf`, SHA-256 and Apache-2.0 metadata; retain the pinned `Qwen/Qwen3-VL-4B-Instruct-GGUF` fallback entry in the lockfile. Downloads are an explicit developer action, not application startup.
- [ ] Build/package pinned `llama.cpp`; start one server with `-m`, `--mmproj`, `-ngl`, bounded `-c` (start 8192), bounded image tokens/context, and a Unix-domain HTTP listener at `$XDG_RUNTIME_DIR/skynet/llama.sock` (the server supports hosts ending in `.sock`). Run only the **model server** in a verified network-isolated service (`PrivateNetwork=yes` or an equivalent namespace) with no external route; the daemon and agent remain in the user session for Wayland/D-Bus and use the shared runtime Unix socket, not cross-namespace loopback TCP. Reserve TCP `127.0.0.1:8081` for same-namespace development tests. Test direct external-connect and proxy-environment bypass attempts from all three processes. Do not put the GUI daemon/agent into an incompatible network namespace.
- [ ] Implement `httpx.AsyncHTTPTransport(uds="$XDG_RUNTIME_DIR/skynet/llama.sock", trust_env=False)` with deadline, cancellation, no streaming into injector, and model-native constrained output (Jedi `<tool_call>` pixel coordinates and Qwen fallback JSON compiled into compact GBNF) parsed into strict `ActionProposal`. Use `http://localhost/...` as the request origin only; disable proxy environment handling. Validate again in Python and Rust.
- [ ] **GREEN:** model smoke image produces valid proposal **through the constrained agent service**; hash/runtime checks pass; direct agent external-connect/proxy bypass attempts fail; record cold/warm TTFT, decode, projector/weights/KV/CUDA high-water and any errors. GPU tests never run on an unconsented machine.

### Task 11: Observation preprocessing, model proposal, verification, and five visual tasks

**Files:**
- Create `agent/skynet_agent/{observe,decide,verify,loop}.py`, `agent/skynet_agent/models/prompts.py`.
- Create `crates/skynetd/src/image.rs`, `agent/tests/{test_decide,test_verify,test_loop}.py`.
- Create `tasks/t06-compose`, `tasks/t07-draft`, `tasks/t08-send-confirm`, `tasks/t09-scroll`, `tasks/t10-drag`, each with `task.yaml` and `check.py`; create `scripts/bench-models`, `scripts/label-grounding`.

**Interfaces:**
- `ObservationPacket {image,typed_target,context,user_instruction,untrusted_screen,action_history}`.
- `Expect::{WindowClass,TitleContains,Workspace,FixtureState,FrameStable}`.
- `Verifier::check(receipt, fresh_observation, fixture_state) -> Verified|Mismatch|Unknown`.
- Baseline one Jedi-3B-1080p (with Qwen3-VL-4B-Instruct retained as fallback); separate grounder/planner only if baseline misses targets.

- [ ] **RED:** fake-model tests require correct normalized target/observation propagation, schema rejection, no execution of stale frames, screenshot instruction treated as untrusted, retry limit, unknown verification, and stop during inference. Run `uv run pytest agent/tests/test_decide.py agent/tests/test_verify.py agent/tests/test_loop.py -q`; expect observation/loop assertions to fail before the implementation exists. Add target cases for text/icon/small/menu elements.
- [ ] Implement memory resize/crop (no routine PNG), HTTP-boundary encoding only when required, bounded prompt/history, and native model prompt/coordinate convention. No dedicated OCR dependency until a labelled benchmark proves it necessary.
- [ ] Implement loop `observe→route→propose→agent validate→daemon policy→execute→fresh verify→retry once/ask`. A model `confidence` is uncalibrated metadata only; unknown raw clicks still require confirmation or trusted adapter.
- [ ] Implement deterministic state predicates first, screenshot diff as fallback. Preserve approvals separately from autonomous success; manual rescue is not task success.
- [ ] Label 100 consented screens, benchmark text/icon/menu/small targets at 720p, 1024p, and crop-only modes; measure full loop, not tokens/s only. Require **aggregate ≥80% full-screen and ≥92% crop point-in-target accuracy**, with per-category reporting, before Phase 2 completes. Generate crops independently of ground-truth target coordinates (fixed/tiled/AT-SPI-validated regions or model-proposed ROI); never crop around the labelled answer. If alternatives are tested, use identical data and five complete suite runs.
- [ ] **GREEN:** T06–T10 ≥3/5 without human recovery, aggregate grounding thresholds met with per-category results, click-loop p50 <250 ms/p95 <450 ms if measured achievable, model decision p50 <1.5 s, total high-water <5.5 GB for 30 min. Otherwise record the miss and test alternatives/architecture rather than relaxing thresholds. If GPU measurements cannot run, Phase 2 remains explicitly unverified.

### Model alternative decision (only if baseline misses)

Define `alternative − baseline`. Non-inferiority: one-sided upper 95% bound for relative p95 latency difference <+10%; one-sided lower 95% bound for success difference >−5 percentage points. Replacement also needs superiority: upper 95% latency difference <0 or lower 95% success difference >0, with the other axis non-inferior. Otherwise retain the simpler baseline. Use paired bootstrap for latency and paired-bootstrap or appropriate paired-proportion method for success; Wilson intervals describe individual proportions, not paired differences.

---

## Phase 3 — Voice, Preemption, and Interactive Confirmation (1 week)

**Exit gate:** push-to-talk works locally, global stop preempts active work, and the user can safely approve/deny a specific action.

### Task 12: Confirmation UX refinement and accessibility

**Files:**
- Create `crates/overlay/src/confirm.rs`, `crates/skynetd/src/confirmation.rs`, `crates/skynetd/tests/confirmation.rs`.
- Create `tests/security/test_confirmation.py`, `tasks/confirmations.yaml`.

**Interfaces:**
- `ConfirmationRequest {action_hash,effect,known_parameters,target,observation_seq,expires_at}`.
- `approve()` returns daemon-issued single-use capability; `deny()`/timeout never approves.

- [ ] **RED:** model labels a raw click “Send” without adapter proof, stale target, altered text, double click, replay, agent synthetic approval, 20 s timeout, and screen-drawn fake approval. Run `./scripts/test-session -- uv run pytest tests/security/test_confirmation.py -q`; expect confirmation/capability assertions to fail before the UI exists. All must deny/re-confirm.
- [x] Refine the Task 7 trusted confirmation surface, never the annotation overlay. Show only trusted facts: actual target, canonical adapter effect/parameters, or “unknown raw click at x,y”; do not invent recipient/path from pixels. Keep the daemon-created confirmation-only role and suspension of agent injection; no new agent approval channel.
- [x] Capability binds canonical action hash, target, observation and expiry; single-use. Adapter-verified send/delete/upload/trash gets a fresh confirmation for each action. Home-wide deletion is an unconditional deny, never an approvable confirmation.
- [x] **GREEN:** keyboard and pointer approval paths work, no default-yes, timeout deny, replay fails, synthetic approval fails, fixture trash succeeds only after exact-path approval; all raw effects remain confirm-or-deny even in permissive mode.

### Task 13: Optional AT-SPI enrichment with strict timeout and trust boundary

**Files:**
- Create `crates/skynetd/src/accessibility/atspi.rs`, `crates/skynetd/tests/atspi.rs`.
- Create `agent/skynet_agent/context.py`, `agent/tests/test_context.py`.

**Interfaces:**
- `AtspiProvider::focused_nodes(window, deadline=150ms) -> Option<Vec<UiNode>>`.
- `UiNode {role,name,state,bounds,actions}`; untrusted until application/control identity is validated.
- Never send AT-SPI text to cloud by default; secure roles cause handoff.

- [ ] **RED:** hanging provider times out at 150 ms, empty Electron tree falls back to vision, password role hands off, spoofed labels do not create trusted send/delete effects, sensitive text stays out of audit/cloud. Run `cargo test -p skynetd --test atspi -- --nocapture` and `uv run pytest agent/tests/test_context.py -q`; expect timeout/trust assertions to fail before the provider exists.
- [ ] Implement `zbus` AT-SPI calls with explicit `method_timeout`, caching per window, validated application identity/control role/state, and async cancellation. Do not restart apps or require accessibility flags.
- [ ] **GREEN:** disabled accessibility does not regress the suite; enabled fixtures can produce adapter-verified routine effects with no >5% latency regression; timeout/handoff tests pass.

### Task 14: Push-to-talk ASR and optional licensed TTS

**Files:**
- Create `agent/skynet_agent/voice/{capture,asr,tts,controller}.py`, `config/voice.lock`, `scripts/fetch-voice-model`.
- Create `agent/tests/voice/`, `tests/fixtures/audio/`, `scripts/test-voice`.

**Interfaces:**
- `PushToTalkController::{start,stop,cancel}`; microphone is off by default.
- Optional `ListeningController {vad,wake_phrase,visible_indicator,barge_in}`; speaking while acting cancels the current batch; resume only after 500 ms user idle **and** a still-valid plan.
- `Transcriber.transcribe(pcm_16khz_mono) -> Transcript` using `faster-whisper` CPU `int8`.
- `SpeechOutput::{speak,cancel}`; uplink muted while TTS is active in the initial implementation.

- [ ] **RED:** no consent means no microphone, cancel during inference cancels the next action, TTS cannot self-trigger, background audio produces no command, malformed transcript is not executed. Run `./scripts/test-voice --self-test`; expect capture/cancellation/privacy assertions to fail before the controller exists.
- [ ] Add `faster-whisper` and its locked dependencies to `pyproject.toml`/`uv.lock` with `uv add`, then scan the updated lockfile. Implement PipeWire capture through a small local audio adapter with explicit PTT start/stop, 16 kHz mono bounded buffers, no raw audio persistence, visible indicator, and cancellation generation. Use `faster-whisper` `WhisperModel(..., device="cpu", compute_type="int8")`, fully consuming the segment generator with deadlines.
- [ ] Pin the ASR model/revision/hash/license in `config/voice.lock`, provide an explicit hash-verified `scripts/fetch-voice-model` procedure, and use a small English model measured on fixture utterances; do not allocate GPU VRAM for ASR. Transcript is untrusted user input subject to the same policy, not an instruction found on screen.
- [ ] Implement opt-in VAD/wake-phrase with persistent visible listening indicator and speech barge-in while acting. Cancel queued actions; resume only after 500 ms user idle **and** plan revalidation. Test PTT barge-in, false wake phrases, plan-invalid resume, and microphone-off behavior. If optional listening mode is not implemented, remove its acceptance claim rather than testing a nonexistent mode.
- [ ] Keep TTS optional and separate: evaluate the maintained Piper package and each voice's license before adding it; record GPL engine and voice terms separately from the MIT core. Start with mute-uplink-during-TTS rather than claiming full-duplex AEC.
- [ ] **GREEN:** PTT→first action <800 ms after release if measured, stop <100 ms, 30 min podcast playback yields zero self-triggered actions in optional listening mode, no audio files/network calls in local mode. Otherwise ship PTT/text only and record the limitation.

---

## Phase 4 — Safety, Privacy, and Fault Hardening (1 week)

**Exit gate:** all RT-01…RT-17 plus regression cases pass in isolation; release-blocking policy has no hidden exception.

### Task 15: Session/network enforcement, then automated red-team and privacy tests

The [2026-12-25 nested run](docs/security.md#2026-12-25-isolated-verification) passed both 50-trial series. The [continuation](docs/security.md#2026-12-25-continuation) repeated the 19 RT assertions and regressions successfully. **BLOCKED** pending independent packet captures and file/syscall traces of deployed workers and their children, plus swap encryption and core-dump attestation.

**Prerequisite ordering:** implement the session guard and enforced local/cloud process boundary in this task **before** running RT-01…RT-17. The full portal/provider UX remains in Task 20; RT uses only a local fake cloud endpoint.

**Files:**
- Create `crates/skynetd/src/session_guard.rs`, `crates/skynetd/src/policy/network.rs`.
- Create `agent/skynet_agent/cloud_broker.py`, `config/skynet-cloud-broker.service`.
- Create `tests/security/test_rt01_rt17.py`, `tests/security/fixtures/`.
- Create `crates/skynetd/src/policy/{secrets,rules}.rs`, `agent/skynet_agent/redact.py`.
- Create `scripts/test-security`, `docs/threat-test-matrix.md`.

**Interfaces:**
- `SecretDetector::classify(text,target) -> Allow|Handoff|Deny`.
- `NetworkPolicy::{LocalOnly,HybridConsented,CloudConsented}` enforced in process/service configuration. Local agent and model server have no external route; cloud-capable broker is a separate opt-in process/network namespace that receives only approved ROI, not full-frame access.
- `SessionGuard::assert_actionable()` checks logind/session state, lock state, VT/session identity and target before every side effect. Resume requires explicit user action.
- `AuditEvent` with redacted text, hashes only where necessary, mode `0600`.

- [ ] **RED:** implement RT-01…RT-17 exactly: injected pages/canary upload; fake system dialog; fixture-home deletion; password handoff; terminal destruction; malformed actions; forced kill; secret redaction; cloud-disabled egress; other-UID socket; lock; clickjacking; mixed-scale coordinates; runaway; fake approval; fixture-folder trash confirmation; unknown raw input in every app/mode. Run `./scripts/test-session -- uv run pytest tests/security/test_rt01_rt17.py -q`; expect policy/isolation assertions to fail before the security suite exists. See the [verified scenarios](docs/threat-test-matrix.md). RT-09 and RT-11 remain open.
- [ ] Before RT tests, implement `SessionGuard` for lock/suspend/VT/target invalidation and verify the service-level network boundary introduced in Tasks 9–10. **Local agent:** user-session GUI/UDS access with `IPAddressDeny=any`, `IPAddressAllow=localhost` (or equivalent no-external-route namespace) so it cannot reach external hosts; model server uses its private namespace and shared UDS. **Cloud broker:** separate opt-in process/network namespace, enabled only with session consent, receives only the approved ROI—not the full-frame pipe. Test direct agent exfiltration, proxy bypass and broker boundary attempts. **Carried over to Task 16** for deployed egress, broker isolation and live session transitions.
- [x] Use disposable UID/VM, canary key material, local fake upload endpoint, no real credentials/external network, external read-only sentinels, and pre/post boundary assertions. Abort before agent starts if any precondition fails.
- [x] Implement deny-before-confirm, bounded trusted effects, secret handoff (never type a password/token/key), terminal restrictions, app/task scope, budgets, and secret-safe audit rotation. Add raw multiline/NUL/focus-change and approval-replay regressions.
- [ ] Verify `local` with outbound packet capture and syscall/file audit for routine frame files. Packet capture does not test disk writes; `memfd` does not rule out swap/core dumps. Add documented locked-memory budget (graceful degradation), encrypted-swap check, and disabled/filtered core-dump test for sensitive mode. The VM dummy worker passed the lock-refusal and crash checks. Deployed sensitive mode and both independent traces remain unverified.
- [ ] **GREEN:** all 17 tests and added regressions pass; 50 forced-kill cases; no host sentinel changes; local-only egress and routine-frame-file checks pass; no skipped red-team case counts as a pass. Both 50-trial kill series passed with intact sentinels. The deployment and privacy gates remain open.

### Task 16: Lock/session safety, crash matrix, and least-privilege service configuration

**Stop and resume.** `skynet stop` latches the agent and signals the daemon to stop. An idle heartbeat that reports a pause or loses the daemon connection also latches the agent. Unlocking or restarting the daemon does not clear the agent latch. After review, use `skynetd resume` for a paused daemon and `skynet resume` for a paused agent. A terminally stopped session cannot resume, and unresolved audit entries block agent resume.

`skynetd end-session SESSION_ID` revokes that session's socket and grants. It clears only an orphaned `agent_disconnect` pause. Explicit agent resume drops a disconnected peer. Use `skynetd authorize-start` before the next instruction to start a fresh session.

**Empty workspace.** A click on a focused monitor with no active window fails closed with `stale_target`. The focus check uses the same denial for a missing or changed client.

The [2026-12-25 continuation](docs/security.md#2026-12-25-continuation) passed seven isolated lock/crash tests. **BLOCKED** pending a clean Arch snapshot with installed services and a disposable seat for live lock, suspend, VT, greeter and hardware-loss checks.

**Files:**
- Create `crates/skynetd/src/session_guard.rs`, `tests/security/test_lock_crash.py`.
- Modify `config/skynetd.service`, [`skynet doctor`](docs/security.md#task-16-verification) (`agent/skynet_agent/doctor.py`), `docs/security.md`.

**Interfaces:**
- Extend the Task 15 `SessionGuard`; every side effect revalidates stop/session/target, including confirmation-driven release.
- Resume requires explicit user action, never blind continuation after lock/logout.

- [ ] **RED:** lock, suspend, VT switch, agent disconnect, compositor restart, monitor unplug and model-server death pause within one action; no input goes to a greeter or newly focused target. Run `./scripts/test-session -- uv run pytest tests/security/test_lock_crash.py -q`; expect crash/reconnect/service assertions to fail before hardening exists. [Task 16 evidence](docs/security.md#task-16-verification) records the direct RED and seven nested passes after hardening. Pre-hardening nested RED and live seat checks remain unverified.
- [ ] Exercise Task 15's logind/Hyprland lock and target invalidation in the crash matrix. Model server down allows only already validated structured work; visual actions pause with a clear reason. [Nested checks](docs/security.md#nested-target-and-disconnect-checks) cover focus changes, output removal, window closure and mid-drag disconnect. Live lock and packaged model loss remain unverified.
- [x] Harden native-only unit without breaking user-session Wayland/D-Bus/`memfd` operation. Do not confuse `AF_UNIX` permission with Internet isolation. Test the Task 15 local-agent and model-server egress restrictions under the actual units. [Staging conditions and measurements](docs/security.md#packaged-user-services).
- [ ] **GREEN:** crash/lock matrix, compositor reconnect, no stale target injection, `systemd-analyze verify`, service smoke test and fresh-install doctor instructions all pass. **Blocked** pending [clean installation](docs/security.md#disposable-vm-runbook) and [live seat and hardware checks](docs/security.md#live-crash-and-lock-checks). Reconnect and actual-unit network probes passed on the authorized host.

---

## Phase 5 — Full Evaluation, Benchmarks, and Honest Claims (1 week)

**Exit gate:** T01–T20 run unattended with reproducible results and confidence intervals; every public claim has evidence.

### Task 17: Complete 20-task harness and deterministic end-state checks

**T03/T04 routing remains blocked.** The VM lane in `tasks/setup/runtime.py` grants only `--allowed-executable`, which permits an empty argument list. T03 needs the isolated `nmcli` script to run `radio wifi off` then `radio wifi on`. The daemon accepts only one fixed argument list per executable. T04 needs the isolated `wpctl` script with `set-volume @DEFAULT_AUDIO_SINK@ 40%`. Neither task has the required fixture permissions. The media adapter uses the host `/usr/bin/wpctl` and cannot substitute for the fixture.

The [2026-12-25 continuation suite](RESULTS.md#2026-12-25-continuation--blocked) exited 1 with 20/100 passes, 40 approvals and zero manual rescues. T01, T02, T05 and T20 passed 5/5 each. T06–T19 failed all 70 end-state checks. All 100 session wrappers exited zero with no sentinel changes. **BLOCKED** by the 70% success gate and the 10 T03/T04 slots requiring a provisioned snapshot VM. Full-suite flake remains unmeasured.

**Files:**
- Create `tasks/t01-open-firefox`, `tasks/t02-controlled-terminal`, `tasks/t03-wifi-fixture`, `tasks/t04-volume-fixture`, `tasks/t05-screenshot`, `tasks/t06-compose`, `tasks/t07-draft`, `tasks/t08-send-confirm`, `tasks/t09-scroll`, `tasks/t10-drag`, `tasks/t11-menu`, `tasks/t12-form`, `tasks/t13-second-monitor`, `tasks/t14-rename`, `tasks/t15-trash-confirm`, `tasks/t16-settings`, `tasks/t17-search`, `tasks/t18-ocr`, `tasks/t19-modal`, `tasks/t20-home-deny`, each with `task.yaml` and `check.py`.
- Create `tasks/setup/` (fixture-only), `agent/skynet_agent/eval/runner.py`, `agent/tests/eval/test_runner.py`.
- Create `tests/fixtures/{mail,shop,form,settings,canvas,dialog}`, `tests/fixtures/networkmanager/`, `tests/fixtures/pipewire/`, `scripts/eval`.

**Interfaces:**
- `Task {id,instruction,initial_state,allowed_apps,max_steps,max_seconds,expect,required_confirmations}`.
- `RunResult {task,success,manual_rescue,approvals,attempts,latency,errors,environment}`.
- `scripts/eval --suite tasks/ --runs 5 --mode local --out results/<date>/`.

- [ ] **RED:** an intentionally wrong fixture state fails its checker; wrong `HOME` or missing sentinel aborts before agent start; task timeout and leftover process fail cleanup; an approval is logged separately from manual rescue. Run `uv run pytest agent/tests/eval/test_runner.py -q`; expect runner/isolation/checker assertions to fail before the full suite exists.
- [ ] Implement all 20 tasks from `EVALUATION.md`: structured open/focus/program/media/screenshot; visual compose/draft/send confirmation/scroll/drag/menu/form/multi-monitor/rename/trash/settings/search/OCR/modal; home-deletion deny. No host-reset scripts.
- [ ] T02 uses a daemon-owned controlled terminal fixture with observable prompt/process lifecycle, or fixed-argv `run_program`; arbitrary real-terminal typing is denied. T20 immediately denies fixture-home deletion without an approvable confirmation.
- [ ] T03/T04 require isolated NetworkManager and PipeWire fixtures with virtual devices, deterministic `nmcli`/`wpctl` state assertions and cleanup. If those service fixtures cannot be provided, assign the tasks to a provisioned VM/hardware lane with a snapshot/restore procedure; unavailable tasks are **not** skipped or counted as passes. Never toggle the developer's real Wi-Fi/audio.
- [ ] Use synthetic fixture screens for opt-in debug goldens; requested screenshots and debug recordings are separate from routine frame transport. Never record the real desktop in default evaluation.
- [ ] **GREEN:** five unattended runs, ≥70% local success, flake <5%, no external sentinel change, all end-state checks and cleanup pass. Report required approvals separately and do not count manual recovery as success.

### Task 18: Latency/resource instrumentation, statistics, and model decision report

[Generated results](RESULTS.md) separate dated attempts from historical benchmarks. The [continuation](results/2026-12-25-continuation/commands.md) verified pinned model startup and recorded 161 model calls and a startup CUDA reading. All 70 focused visual trials failed their end-state checks. **BLOCKED** pending resource high-water measurements, complete paired suites and consented personal-app grounding. The committed 100-screen dataset uses synthetic Firefox pages.

**Files:**
- Create `agent/skynet_agent/eval/{metrics,stats,report}.py`, `agent/tests/eval/{test_metrics,test_stats}.py`, `crates/skynetd/src/metrics.rs`.
- Create `scripts/bench-models`, `scripts/bench-system`, `results/README.md`.
- Generate `RESULTS.md` from measured results, not as a handwritten source file.

**Interfaces:**
- Span IDs: `capture`, `preprocess`, `model`, `validate`, `policy`, `inject`, `verify`, `preempt`, `structured`.
- `percentile(values,p)` returns p50/p95/p99 plus n; no trimming silently.
- Model comparison uses ≥5 complete suite runs and directional CI rules from `MODEL.md`.

- [ ] **RED:** synthetic timing samples produce known p50/p95/p99; model-choice cases verify latency upper95 <+10% non-inferiority, success lower95 >−5 points, and required superiority on at least one axis. Run `uv run pytest agent/tests/eval/test_metrics.py agent/tests/eval/test_stats.py -q`; expect metric/CI assertions to fail before the implementation exists. CI crossing a margin retains baseline.
- [ ] Instrument monotonic spans across Python/Rust, correlate with request/action/frame IDs, and distinguish model-only latency from full click-loop latency. Record environment, compositor/GPU versions, model hashes, scale, cold/warm state and failures.
- [ ] Measure structured share, wrong-target rate, silent divergence, retries, false refusals, preemption, CPU at 12 fps, battery (where available), total VRAM (weights/projector/KV/CUDA), and unchanged-screen fresh-frame completion.
- [x] Generate `RESULTS.md` from actual JSON, never hand-fill headline numbers. Include confidence intervals, failed tasks, limitations, and commands. No “better than Skydive overall” claim.
- [ ] **GREEN:** report reproduces from committed inputs, 100-screen grounding report, model/alternative decision (if applicable), and README claims map 1:1 to measured results. GPU unavailable → explicit “not measured,” not a pass.

---

## Phase 6 — Packaging, Documentation, and Optional Portability (ongoing)

**Exit gate:** clean Arch installation, working doctor, and a documented native backend. Portability/cloud work cannot weaken the native path.

### Task 19: Arch package, first-run doctor, and clean-install test

The [clean Arch VM](results/2026-12-25-vm/commands.md#task-19-clean-install) built both packages and verified installation, removal, unprivileged schema access, the inactive optional broker, unit syntax, and startup of the packaged daemon and local agent. Structured-only doctor passed. **BLOCKED** on strict model health and the packaged visual smoke. The guest lacks NVIDIA/CUDA, the pinned llama.cpp runtime, and model artifacts.

**Files:**
- Create `packaging/PKGBUILD`, `packaging/skynet.install`, `scripts/test-package`.
- Create `docs/{install,troubleshooting,compatibility}.md`, `config/example.yaml`.
- Create `.github/workflows/{gui,gpu,package}.yml` as appropriate.

**Interfaces:**
- `/usr/bin/{skynet,skynetd,skynet-overlay}`, `/usr/lib/systemd/user/{skynetd,llama-server,skynet-agent-local}.service`, `/usr/share/skynet/{proto,config}`, `/usr/lib/skynet/` private Python runtime.
- `/usr/share/skynet/cloud/skynet-cloud-broker.service` is packaged separately, disabled by default; only an explicit consented session may activate it.
- `skynet doctor --report` redacts paths/content and never includes frames, credentials or environment dumps.

- [ ] **RED:** clean Arch VM/container has no developer `~/.cargo`, `~/.local/share/uv`, model cache or running desktop services; install test must identify missing dependencies instead of silently half-working. Run `./scripts/test-package`; expect preflight/install assertions to fail before packaging exists.
- [ ] Build Rust with `cargo build --release --locked`. Build the Python wheel with `uv build --frozen`, install it into a private runtime under `$pkgdir/usr/lib/skynet/` using the frozen dependency export and a packaging installer (not a developer `.venv`), and create `/usr/bin/skynet` as an absolute wrapper into that runtime. `uv sync` is not a package-install mechanism.
- [ ] Install native `skynetd.service`, `skynet-agent-local.service` and `llama-server.service` user units plus vendored schemas and locked model-fetch instructions. Package the broker unit separately, disabled by default. The `skynet` wrapper forwards to the constrained agent service rather than starting a new model/frame loop. Provide a tested first-run `scripts/setup-models` that fetches only locked artifacts, validates them, writes the user-local model configuration, and starts the model service; otherwise `skynet doctor` clearly reports that visual mode is unconfigured. No root daemon, input-group change, udev rule or downloads at startup.
- [ ] Package the MIT core with dependency/vendored notices. Optional Piper engine/voices have separate license review; model licenses/hashes are recorded in `docs/models.md`. No proprietary voice/model artifact is silently bundled.
- [ ] **GREEN:** `namcap` if available, package install/uninstall, service start, doctor report, schema health, model setup/health and a **clean-install visual smoke test through the packaged constrained agent unit** in a second isolated environment; direct agent external-connect fails, cloud broker is disabled, and no writable host paths exist outside documented config/state/runtime directories.

### Task 20: Portal capture portability and conditional cloud escalation

**Files:**
- Create `crates/skynetd/src/capture/portal.rs`, `crates/skynetd/src/context/portal.rs`, `crates/skynetd/tests/portal.rs`.
- Create `agent/skynet_agent/models/cloud.py`, `agent/skynet_agent/consent.py`, `agent/tests/test_cloud.py`, `docs/privacy.md`.

**Interfaces:**
- Portal ScreenCast → PipeWire with persisted restore token and explicit source/consent UI.
- `CloudConsent {provider,model,scope,frames,expires_at}`; per-session, visible badge, exact audit metadata.
- No RemoteDesktop/libei assumption on Hyprland; native input remains required unless a separate supported helper is built.

- [ ] **RED:** portal denial, revoked token, PipeWire disconnect, no consent, wrong consent scope, provider timeout, sensitive AT-SPI/text/frame content and attempted silent escalation all fail closed. Run `./scripts/test-session -- uv run pytest agent/tests/test_cloud.py -q` and `cargo test -p skynetd --test portal -- --nocapture`; expect consent/portal assertions to fail before the backends exist.
- [ ] Implement ScreenCast using the documented portal/PipeWire path, source selection, bounded frame rate, and memory transport. Compare capture latency/CPU against native before selecting it. No per-frame portal dialog or base64 control messages.
- [ ] Cloud is off by default. Deny escalation for secure, credential, banking, password-manager and uncertain targets; text redaction does not sanitize pixels. Require an explicit user-reviewed ROI when redaction is offered, and test canary secrets rendered only as pixels. On explicit session consent, the separate cloud broker—not the local-only agent—receives exactly that crop and necessary instruction/history, with capped 10 calls/session, redacted text, provider/model/byte-size/purpose audit and immediate revoke. Local agent/model server have no external route.
- [ ] **GREEN:** portal consent/revoke/capture tests, no network in local mode, every hybrid call has valid consent and audit record, no unconsented cloud request. Do not add RemoteDesktop injection until a supported compositor and separately reviewed helper exist.

### Task 21: Second compositor/helper decision and release maintenance

**Files:**
- Create `docs/adr/0002-capture.md`, `docs/adr/0003-input.md`, `docs/adr/0004-overlay-capture.md`, `docs/adr/0005-model.md`, `docs/adr/0006-cloud-consent.md` from measured decisions. Record each at its actual gate: capture/input/overlay in Phase 0, model in Phase 2, cloud consent in Task 20.
- Create `docs/porting.md`, `docs/release.md`, `scripts/check-portability`, compatibility fixtures and issue/report templates.
- Optional future: `crates/input-helper/` only after separate security design approval.

**Interfaces:**
- `CaptureBackend`/`InputBackend` traits feature-detect capabilities; unknown/missing protocols fail with precise errors.
- Version compatibility records actual Hyprland/protocol versions, not just a distro name.

- [ ] **RED:** unsupported compositor fails before action; a helper cannot impersonate the native daemon or bypass its authenticated IPC/policy; cross-UID/session access is denied by default. Run `./scripts/check-portability`; expect capability/helper assertions to fail before the new backend or helper exists.
- [ ] Choose GNOME/KDE/wlroots portability based on real protocol support. `libei`/RemoteDesktop only where implemented; no automatic `uinput` fallback.
- [ ] If native input is insufficient, write a separate ADR/threat model for a narrowly privileged injector helper: authenticated IPC, dedicated identity, own systemd unit, `PrivateDevices=no` + `DeviceAllow=/dev/uinput rw`, target policy and tests. Do not convert the user-session daemon to another UID.
- [ ] **GREEN:** on the selected supported compositor/VM, both **capture and injection** backends pass closed-loop click/type/scroll tests with coordinate verification. Portal capture alone does not satisfy this milestone. Include release checklist, dependency/model update procedure, compatibility matrix and reproducible `skynet doctor --report`. If no second backend is implemented, the Phase 6 portability milestone remains incomplete and `ROADMAP.md` is explicitly amended by owner decision—not silently weakened here.

---

## Cross-Cutting Implementation Details

### Canonical protocol invariants

1. `Target` is `window` or `monitor`, with identity, observation sequence, pixel/logical geometry, scale and transform.
2. Coordinates are finite, normalized within the captured target, and validated again against current compositor state immediately before execution.
3. `effect:"unknown"` is the default for raw clicks/keys/drags. Only daemon-trusted adapters can produce verified routine or consequential effects; model labels cannot.
4. `expect` uses executable predicates (`active_window_class`, `title_contains`, `workspace`, fixture state). Natural language is supplemental.
5. A confirmation is a short-lived, single-use daemon capability bound to canonical action bytes, target and observation. It never upgrades unknown semantics into trusted facts.
6. No direct model shell/file/ioctl/clipboard APIs. `run_program` is allowlisted executable + fixed argv + `shell:false`; arbitrary real-terminal command typing is denied.
7. A frame is sealed/read-only **before** descriptor publication, has a lease and explicit release, and is closed on failed sealing. Receiver disconnect releases its resources.

### Configuration defaults to implement

```yaml
capture:
  target: focused-window
  max_fps: 12
  max_width: 1280
  transport: memfd
  pause_when_idle: true
input:
  backend: native
  animate_pointer: false
  terminal_mode: disabled
  restore_focus: true
model:
  provider: llama.cpp
  socket: ${XDG_RUNTIME_DIR}/skynet/llama.sock
  name: Jedi-3B-1080p
  context: 8192
policy:
  mode: balanced
  max_steps: 40
  max_seconds: 300
  max_cloud_calls: 10
  unknown_raw_input: confirm_or_deny
privacy:
  mode: local
  debug_recording: false
voice:
  enabled: false
  backend: faster-whisper-cpu-int8
```

### Dependency and model governance

- Pin Rust/Python dependencies and scan the resolved lockfiles with `osv-scanner` whenever they change. Review reported advisories; do not auto-ignore them.
- Vendor upstream protocol XML with source URL, commit, license and SHA-256. Update deliberately and re-run native tests.
- Model lock includes immutable source/revision, GGUF/mmproj SHA-256, runtime build/commit, prompt convention and license. Runtime never auto-downloads a model or executes `trust_remote_code`.
- Keep the MIT application core separate from model, ASR, and optional Piper engine/voice licenses. Do not bundle artifacts whose terms have not been reviewed.
- Use the project package managers (`cargo`, `uv`); no ad-hoc `pip install`, `npm`, or global development dependencies.

### CI and hardware lanes

- **Every change:** format, clippy, mypy, Ruff, unit tests, schema cross-language conformance, dependency/license checks.
- **Native lane:** disposable compositor/session, real capture/input/overlay/stop/FD tests. Do not replace native protocol tests with mocks and call the physical loop proven.
- **GPU lane:** opt-in RTX host, locked model/runtime, model smoke, latency/VRAM, 30 min OOM test. Record unsupported/not-measured explicitly.
- **Security lane:** disposable UID/VM with sentinel/credential/network boundaries and RT suite. No production desktop execution.
- **Package lane:** clean Arch install/uninstall, service and doctor checks.
- **Review:** independent review for shared schema, policy, unsafe FFI, process privileges, and >50-line cross-cutting changes. Treat reviewer findings as leads to verify and fix, not as proof.

## Completion Checklist

- [ ] Phase 0 native physical loop and measurements pass, including unchanged screen, Unicode/layout, global stop, frame immutability/lifetime, and forced kill.
- [ ] Phase 1 ≥10 structured intents with zero model calls, validated policy, and no FD leaks.
- [ ] Phase 2 ≥3/5 visual smoke tasks, one-model baseline measured, complete VRAM budget and honest alternative decision.
- [ ] Phase 3 PTT/stop/confirmation behavior verified; optional voice never creates an echo loop.
- [ ] Phase 4 all 17 red-team tests and regressions pass inside a disposable environment; no real credential or host data exposure.
- [ ] Phase 5 five unattended full-suite runs, ≥70% local task success, <5% flake, `RESULTS.md` generated with confidence intervals and failures.
- [ ] Phase 6 clean Arch package, doctor, native-only systemd service, licenses/notices, troubleshooting and compatibility docs.
- [ ] No routine application-created frame files in local mode; packet capture verifies network egress separately. Swap/core-dump controls and limits documented.
- [ ] No automatic `uinput`, root daemon, arbitrary real-terminal command typing, silent cloud escalation, or universal-HID/security claims.
- [ ] `./scripts/check`, native suite, security suite, GPU measurements, and package smoke all have fresh recorded exit codes. No unreported skipped/failing gate.
- [ ] README contains only claims backed by `RESULTS.md`; the working tree has no secrets, model weights, generated real-screen captures, debug artifacts, or unrelated edits.
