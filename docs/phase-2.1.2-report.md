# Phase 2.1.2 — Concurrency hardening and readiness

## 1. Executive summary

The audit reproduced all six reported failure mechanisms against the exact Phase
2.1.1 source. DEFECT-01 is partially confirmed: parallel HTTP inference requests
were reproducible, while the pinned llama-server configuration already limits
server slots to one. DEFECT-05 is partially confirmed: lost notifications are
an intentional recoverable contract, but state regression and late mutations
needed correction. The other four defects were confirmed. Eight baseline
regression assertions failed under deterministic barriers or real socket
saturation, and the hardened tests pass.

The changes retain Python orchestration, one supervised desktop owner and the
Rust daemon's generation/policy fence. Service model admission now retains the
active HTTP exchange until its response drains, independent of cancellation of
the caller. There is an independently bounded agent control listener, stop epoch
and acknowledgement gating, authoritative phase reporting, per-task revisions,
and isolated bounded noncritical observer mailboxes.

**Readiness — CONDITIONAL GO for Phase 2.1.2.** The final regression and security
checks passed within their recorded coverage, and the corrected runtime completed
the 60-minute controlled soak with clean shutdown. Full live qualification still
requires a successful post-fix combined run. Intermittent `stale_target` retries
have affected the desktop fixture, and the final attempt ended before the
cancellation stage. The eight-hour soak remains a separate production gate.

## 2. Baseline

- Branch `main`; commit `27aef9698d1d6cc4435c87a0ace40d594ee8df4f09e7519fb410d26a9f95e511`
  (`feat(runtime): harden Phase 2.1.1 concurrency and add daemon task fencing`).
- No tracked changes at entry. Existing untracked `packaging/pkg/`,
  `packaging/src/`, `packaging/skynet-0.1.0-1-x86_64.pkg.tar.zst`, and
  `packaging/skynet-cloud-broker-0.1.0-1-x86_64.pkg.tar.zst` are preserved.
- Predecessors `20838c7`, `55bb83f`, `7356acf`, `1b4258c`, `c78ea0a`.
- Read `AGENTS.md`, `docs/runtime.md`, `docs/phase-2.1.1-report.md`,
  `docs/adr/0007-async-runtime.md`, relevant `docs/testing.md`, the supervisor,
  registry, bus, service, session, model transport, daemon fence and harnesses.
- Host verified with `lscpu`, `/proc/meminfo`, `uname -r`, and `nvidia-smi`:
  i5-13450HX, 16 logical CPUs, 16,040,220 KiB RAM, RTX 3050 6GB Laptop GPU
  (6,144 MiB VRAM), kernel `7.4.0-1-cachyos-bore`, Python 3.14.7.
- Baseline synthetic benchmark recorded before edits. Independent baseline
  repro tests ran in a `git archive HEAD` checkout with the new regression tests
  copied in. The baseline nested desktop run reused unchanged Rust binaries
  and the tracked fixtures. Raw evidence lives in `results/phase2.1.2/`.

## 3. Findings matrix

| Finding | Severity | Classification | Baseline evidence | Fix and regression evidence | Residual risk |
|---|---|---|---|---|---|
| 01 — shared inference admission | High | Partially confirmed | Two service clients concurrently entered transport in a held-response test; server slots already pinned to 1 | Shared controller; `test_service_model_clients_share_transport_admission`, three `test_model_admission.py` tests and live cancellation | External processes can bypass service queue; backend error termination may be unknown; no GPU kernel trace |
| 02 — control exhaustion | High | Confirmed | Two partial ordinary Unix requests occupied all configured test slots; runtime status rejected | Separate same-UID control listener; `test_control_socket_survives_partial_execution_clients` and existing queue flood/cancel/security tests | Deliberate same-UID exhaustion of control capacity itself remains bounded; legacy main-socket callers still share ordinary capacity |
| 03 — stop/resume transaction | Critical | Confirmed | Barrier held daemon acknowledgement; resume succeeded prematurely; failed stop also allowed resume. Additional health-stop stale resume reproduced during review. | Close admission, stop epoch, pending count, acknowledgement latch shared by explicit and daemon-health stops; `test_resume_rejected_during_daemon_stop`, `test_failed_stop_requires_new_successful_ack`, `test_stale_resume_cannot_override_daemon_health_stop` | A failed daemon stop requires successful re-stop and explicit resume; native actions already committed cannot be reversed |
| 04 — async task progress | Medium | Confirmed | Held fake daemon was acting while async task snapshot said `running` | Always use authoritative context callback; bounded IPC phase mailbox; `test_async_submit_reports_phase_without_stream` | Existing phase vocabulary retained; external phase stream is advisory and can drop frames |
| 05 — notification state/order | High | Partially confirmed | Delayed queued publication arrived after cancellation; revisions absent; late phase overwrote cancelling | Snapshot revisions, captured lifecycle events, bulk terminal notifications, cancellation/terminal immutability, gap counters; `test_task_notifications_have_state_revisions`, `test_cancelling_phase_and_terminal_record_are_immutable` | Bounded registry eviction means old terminal snapshots are unavailable; subscribers must reconcile |
| 06 — observer interference | Medium | Confirmed | Stalled synchronous callback blocked healthy observer while scheduler continued | Bounded isolated mailboxes, disconnect on overflow, async removal; `test_slow_observer_cannot_block_healthy_observer`, `test_async_observer_mailbox_overflow_isolated`, `test_observer_subscription_capacity_is_bounded` | Trusted critical callbacks remain inline; noncooperative synchronous callbacks cannot be forcibly killed and shutdown exposes unresolved workers |

## 4. Source evidence, reproduction and design decisions

Line references are to the baseline (`B`) or this working tree (`F`). Reproduction
logs `baseline-reproductions.txt` and `baseline-reproductions-extra.txt` contain
the actual assertions and counts. The subsequent targeted run passed 164 tests.

### DEFECT-01 — Model inference and cancellation

`agent/skynet_agent/service.py:B405,B1131` created a separate VLM client for each
standalone proposal, while `AgentSession` created another through the same
factory on a vision fallback. `models/llama.py:B1319` directly awaited the
bounded HTTP request. The ordinary IPC semaphore limited clients but did not
serialize model operations. A held transport response and concurrent foreground
client caused the baseline assertion `parallel inference reached the model
transport`. This demonstrates multiple outstanding model operations and queue
pressure; no physical simultaneous GPU computation was measured. The manifest
runtime at `models/runtime.py:207` and `config/llama-server.service:20` already
sets `-np 1`. Existing backend scheduling can accumulate waiting HTTP work even
with one slot.

`service.py:F465,F510,F1347` and `models/llama.py:F1326` pass the same
`models/admission.py:F41,F107` controller to standalone proposal, supervised
`propose` and `propose_plan` (including single-propose fallback in `decide.py:427`).
`session.py:1037` uses the injected factory. Structured routing bypasses vision
when applicable. The controller has one lazy model exchange worker, 32 queued
requests, three foreground turns before a waiting independent proposal, and FIFO
selection within each class. The worker owns the permit across response drain.
A waiting cancellation removes its request immediately; an active cancellation
releases the caller/desktop task and keeps the worker's permit. Stop pauses the
queue, rejects waiting requests and trips active caller cancellation; epoch
checks fence a stale standalone proposal even across stop/resume. Exceptions
whose backend termination is unknown halt admission. Shutdown exposes model
worker status and unknown backend termination separately. It cannot report a
clean service shutdown if backend termination is unconfirmed.

Tests hold both transport and cancellation with events and assert queue capacity,
foreground fairness, single entry, exception fencing, and release. The real
server model cancellation probe generates an image locally and completes a
follow-up inference after drain. The combined nested test cancels a supervised
vision task, queries its fencing result, and stops a pending fixture confirmation
while a separate real inference is active. No additional model or provider was
loaded. Per-client semaphores or holding the desktop lock during inference would
fail to cover standalone calls. Aborting HTTP and immediately releasing the
permit cannot establish backend computation termination. No nested admission
acquisition is used. Standalone `eval/inference.py:371` tools run outside the
service and rely on the existing pinned backend slot. The cloud broker is a
separate service; the desktop service's local factory selects its local VLM.
No cross-process queue arbitration is claimed.

### DEFECT-02 — Reserved control capacity

At `service.py:B66,B355,B649`, all accepted connections competed for 32 slots;
clients could hold slots using incomplete requests or synchronous execution.
Regression sets normal capacity to two, opens two actual Unix sockets, sends
partial JSONL, waits until both are admitted and issues `agent.runtime_status`
and stop through the real client. Baseline runtime status returned `ok=false`.
The existing long-running queue-flood and concurrent cancellation tests exercise
execution saturation and task control as well.

`service.py:F86,F284,F765,F814` reserves eight connections on `agent.ctl`
for cancellation/status/runtime status/task status/tasks/stop/resume, independent
of the 32 ordinary slots. Both listeners preserve socket-directory permissions,
0600 sockets, peer UID checks, bounded single-frame parsing, and a five-second
absolute read deadline (`transport.py:F196`). Control requests are at most
64 KiB. Older clients can still use `agent.sock`; new clients fall back on missing
control path. Noncontrol requests on the reserved path are rejected. Shutdown
closes listeners, bounds client joins, closes half-open transports, and tracks
unresolved clients. Thread-start failure releases connection bookkeeping and
capacity. There is no pre-classification of untrusted partial main-socket frames;
a shared listener plus priority after parsing cannot offer the same isolation.
Rust `control.sock` and `skynet-stop.sock` remain independent of AgentService.

### DEFECT-03 — Linearizable stop transaction

`service.py:B793,B950` could clear the supervisor stop latch while an earlier
service stop was waiting for independent daemon acknowledgement. The baseline
barrier test held `signal_daemon_stop`; resume returned `ok=true`. An injected
failed acknowledgement also allowed resume. The final `service.py:F947,F1123`
closes supervisor admission while holding the control lock, advances a monotonic
epoch, latches stop, pauses model admission and counts pending stop transactions.
Supervisor `close_admission` and `emergency_stop` (`runtime/supervisor.py:F550,F555`)
serialize with submit and cancel the queue and active token. The control lock is
released for daemon calls and audit. The pending transaction remains unresolved
until daemon acknowledgement and session preemption/audit complete. Resume takes
an initial epoch, checks it again while holding the control lock, verifies all
stops resolved successfully and requires the desktop worker to quiesce. Explicit
resume remains necessary. Stale epochs cannot reopen admission. Failed/timeout
acknowledgements leave the latch closed. Repeated stop is safe and idempotent
with respect to authority. Pending confirmations are revoked by the existing
Rust stop gate. A new model request cannot regain an old task generation.

The initial hardening review found a further reachable stop entry point at
`service.py:F694`: an unhealthy daemon heartbeat directly stopped the supervisor
without entering the service epoch transaction. The audit-gate barrier regression
`test_stale_resume_cannot_override_daemon_health_stop` reproduced a stale resume
returning true on that implementation. Raw failure is in
`health-stop-reproduction.txt`. Both supervised and legacy heartbeat failures
now use `_handle_stop`, including transport abort after admission closes and
independent daemon acknowledgement. The initial long soak was intentionally
interrupted after this finding so the corrected implementation can be qualified.

Rejected holding a global lock across daemon RPC and audit I/O because it would
serialize unrelated controls and risk deadlock. Daemon generation guards remain
unchanged at `crates/skynetd/src/server.rs:1966,2636,3951,4078`, including the
cancelled-generation floor, lease and confirmation checks. The acknowledgement
indicates no new authorization for that generation; existing native execution
can still unwind or have committed a side effect. The live native stop harness
measures interruption to last fixture input independently.

### DEFECT-04 — Async progress

At `service.py:B1044,B1375`, `ctx.report_phase` was selected only when an
external stream callback existed. In the async-submit regression, the fake
executor is held inside its propose call and the authoritative snapshot reports
`running` instead of `acting`. `service.py:F1245,F1598` selects the context
callback for any supervised task. The supervisor reports queued/running,
applicable observing, proposing/reasoning, `waiting_for_resources`, confirming,
acting/executing, verifying, cancelling and terminal state. These retain the
existing phase vocabulary. `_PhaseStream` (`F262,F1278`) only enqueues advisory
frames; the original IPC worker drains them. A slow stream no longer performs
socket writes on the desktop worker. The registry receives phase updates before
external callbacks. Events contain typed metadata only. The benchmark budget
contract test was updated from asserting `on_phase is None` to asserting a
callable because authoritative progress is now always present.

### DEFECT-05 — Recoverable notification ordering and terminal state

The baseline runtime contract explicitly permitted cross-lane reordering and
loss under saturation. `runtime/supervisor.py:B469,B713` published notifications
outside registry locks, and `runtime/tasks.py:B335` allowed an in-flight phase
update to replace `cancelling`. A barrier delays queued publication until after
queued cancellation; the terminal notification arrives before the queued one.
Baseline lifecycle payloads lack a revision. The task state itself belongs to
the registry, so ordering alone was not evidence of unauthorized execution.
The separate immutable-state regression proved the late phase mutation.

`runtime/tasks.py:F172,F309,F338,F432` tracks monotonically increasing state
revisions, accepts phase changes only while running, and disallows terminal
mutation even for late fence acknowledgements. Direct fence acknowledgement
remains authoritative in the cancel reply. Supervisor captures the snapshot at
transition time, attaches revision to lifecycle/progress events, and publishes
bulk cancellation terminal notifications after direct safety handling
(`runtime/supervisor.py:F406,F750`). Registry outcomes and handles are resolved
regardless of notification delivery. `events.py:F846` reports gap count from lane
saturation, P4 coalescing/drops and observer disconnection. Consumers ignore
older revisions; revision skips and increases in gap counters trigger status
reconciliation. `agent.tasks` and `agent.task_status` expose the bounded 256
record registry. Terminal outcomes remain immutable while retained; eviction
is explicit and an evicted snapshot is unknown. A durable event store or global
publication lock would add persistence, contention and safety dependencies
without addressing the documented snapshot contract. No resumable history is
claimed after eviction.

### DEFECT-06 — Slow observers

The baseline single dispatcher invoked synchronous and asynchronous handlers
inline (`runtime/events.py:B663`), so a blocked observer delayed other observers.
The scheduler and direct P0/control paths were already independent. The held
synchronous handler prevented a healthy handler's event from arriving. The
hardened `runtime/events.py:F469,F530,F568` gives noncritical subscribers lazy
per-observer FIFO mailboxes (256 events), with at most 16 registered or
still-running retired workers. Overflow disconnects the affected observer,
counts a reconciliation gap and prevents mailbox growth. Synchronous and async
handlers run independently from the dispatcher, cooperative async removal
cancels the callback and synchronous removal stops subsequent deliveries. A
noncooperative synchronous callback is reported unresolved during shutdown;
restart waits for quiescence. Thread start failure disconnects the observer.
Critical and P0 handlers retain direct fail-closed semantics. Regression covers
both slow sync and async handlers, mailbox overflow, subscriber exceptions,
subscription capacity and existing critical failure/restart tests. A general
unbounded executor or thread-per-subscriber without a cap would permit resource
exhaustion. A shared pool could still be saturated by all blocked consumers.

## 5. Additional audit and invariants

| Area | Source and assessment |
|---|---|
| Lock ordering | Supervisor state → registry → token. Service control → supervisor admission/model controller, direct proposal registration control → model-cancel lock. No socket RPC or worker join while holding supervisor state lock. Owner socket exchange is serialized separately. Observer callbacks outside bus lock. Existing `_do_lock` protects desktop turn and heartbeat; resume checks rather than waits for a held desktop turn. |
| Check-to-use and generation | Python token/lease is a local guard with an IPC race. Rust owner/session generation and task-generation floor enforce authorization on actual dispatch. `session.py:247` calls independent fence; direct cancellation ack is distinct from daemon fence. No daemon or policy code modified. |
| Shutdown/submit and ownership | `test_submission_linearizes_with_shutdown`, `test_shutdown_with_pending_handles_resolves_without_nested_lock`, `test_cancel_before_ownership_acquisition`, `test_desktop_ownership_mutual_exclusion_and_cancellation` exercise races and terminal handles. Supervisor retains unresolved workers and prevents restart. Service now additionally checks client/model worker quiescence before restart, reports unknown backend state and closes half-open IPC. |
| Worker completion during stop | Cancel token set under registry transition, queued items removed/resolved before notification, active ownership released in worker finally. Late phase and fence changes cannot mutate terminal records. Already committed effects remain subject to existing daemon semantics. |
| Model cancellation | Cancellation hooks register against an already-tripped token, queued permits reclaimed immediately, active exchange drains even if caller returns. A transport exception fences the model queue. The controller is per service process and intentionally cannot establish physical GPU termination without backend evidence. |
| Failed acknowledgement | Stop transaction remains paused; direct cancellation exposes `action_fence_confirmed` and existing supervisor failure stops admission on a failed active fence. |
| IPC half-open connections | Independent reserved sockets, absolute request read deadline, slot release in finally, client tracking, bounded join and forced socket shutdown. Same UID verified for both. Legacy main socket can be saturated. |
| Notifications and observers | All lanes, per-observer mailboxes, subscription slots, history, registry and metrics ring buffers are bounded. Event delivery never authorizes actions or gates stop. Critical failure still triggers P0. |
| FDs and threads | Synthetic IPC before and after both show one lazily opened interpreter executable FD (separately inspected), no change in thread count. Service-owned sockets and observer/model workers shut down, subject to explicit unresolved reports for noncooperative callbacks or uncertain backend. Long-run resource evidence below. |

No raw screenshot, instruction, prompt, credential or confirmation content is
added to progress/observer events. Tests use fake transports, generated images,
and isolated nested fixture sessions; no personal desktop data or destructive
actions were used. The real native harness verifies release of held fixture
input. The combined probe holds a fixture-only confirmation and never approves
it. No new background desktop execution was introduced.

## 6. Changed files

| Files | Reason |
|---|---|
| `agent/skynet_agent/models/admission.py`, `models/llama.py` | Shared bounded admission at the HTTP exchange boundary; retain active request until drain, priority and cancellation. |
| `agent/skynet_agent/service.py`, `transport.py` | Reserved control socket, absolute reads, epoch/ack transaction, shared model factory, phase stream decoupling, tracked client shutdown. |
| `agent/skynet_agent/runtime/tasks.py`, `supervisor.py` | Authoritative revisions, phase and terminal immutability, captured and bulk lifecycle snapshots, explicit admission closure. |
| `agent/skynet_agent/runtime/events.py`, `observability.py` | Isolated bounded observers and explicit gaps, maximum for bounded timing samples. |
| `agent/tests/test_runtime.py`, `test_model_admission.py`, `test_llama_client.py`, `test_bench_models.py` | Reproductions, fault injection, controller tests, and phase callback contract. |
| `scripts/test-agent-service`, `test-session`, `test-live-model-cancel` | Opt-in existing model socket binding in the nested harness, separate cancellation/fence/drain timings and combined real cancellation probe. |
| `scripts/qualify-runtime` | Reproducible real-agent IPC microbenchmark and multi-producer synthetic stress qualification. |
| `docs/runtime.md`, `docs/adr/0007-async-runtime.md`, this report, `RESULTS.md`, `results/phase2.1.2/` | Runtime contract, measured evidence, raw data and generated evidence index. |

## 7. Matched benchmark comparison

The final paired `runtime-before-max.json` and `runtime-after-final.json`
runs use identical parameters (50 tasks, 200 burst events, 2 s soak) on the
same host. A measurement-only maximum statistic was added to the baseline
reporting code for comparability. Dispatch timings measure bus dispatch,
including observer enqueue on the hardened path. Actual callback wall time
is independent. The paired `ipc-before-final.json` and `ipc-after-final.json`
use real Unix IPC with a controlled held task, ten cycles, 100 status requests,
ten cancellation acknowledgements, and ten stop/resume cycles without a real
daemon. Values in milliseconds are `p50 / p95 / p99 / maximum`.

| Metric | n before / after | Baseline | Hardened | Result |
|---|---:|---|---|---|
| Event dispatch | 401 / 401 | 0.123 / 0.441 / 0.661 / 1.352 | 0.231 / 0.758 / 1.905 / 2.391 | p95 < 10 ms |
| Status IPC | 100 / 100 | 0.791 / 1.011 / 1.242 / 1.389 | 0.791 / 1.031 / 1.122 / 1.565 | p95 < 50 ms |
| Cancellation IPC | 10 / 10 | 1.245 / 1.504 / 1.504 / 1.504 | 1.188 / 1.426 / 1.426 / 1.426 | Improved |
| Cancel request to worker outcome | 10 / 10 | 1.251 / 1.514 / 1.514 / 1.514 | 1.199 / 1.436 / 1.436 / 1.436 | Improved |
| Stop IPC, no daemon | 10 / 10 | 1.069 / 1.236 / 1.236 / 1.236 | 1.138 / 1.283 / 1.283 / 1.283 | Software ack < 100 ms |
| Synthetic supervised task | 50 / 50 | 1.657 / 2.135 / 3.068 / 3.068 | 1.796 / 2.298 / 2.908 / 2.908 | p50 +8.4%, p95 +7.6%; zero-I/O microtask |
| Idle CPU, one core | one interval each | 0.245% | 0.295% | +0.05 percentage points |
| Idle RSS delta | one interval each | 0.285 MiB | 0.410 MiB | +0.125 MiB |
| Nested actual structured Firefox launch | 1 / 1 | 1523.920 | 1516.838 | −0.46%; small sample |

Both final IPC runs report zero benchmark request failures. Event burst
required zero retries in both versions. The earlier paired measurements are
also retained. The microbench timings are bounded rolling samples. Single
nested launch samples (including a further successful combined run at
1505.346 ms) cannot establish a statistical <5% matched real-task latency
gate. Intermittent fail-closed nested focus/target mismatch occurred on several
combined attempts, including the final post-health-fix combined attempt
(`live-combined-final-attempt.txt`). This existed in the Phase 2.1.1 report
and is retained as a qualification gap. Raw nested run records contain
p50/p95/p99; the older harness did not emit maximum for its 25 status samples.

### Real model and nested desktop cancellation

| Quantity | Result | Evidence |
|---|---:|---|
| Live model caller cancellation ack | 0.297 ms | `live-model-cancel.json`, n=1 |
| Live model caller worker quiescence | 1.369 ms | same |
| Backend response drain | 1833.774 ms | same; intact HTTP exchange, follow-up 1134.546 ms |
| Nested supervised live inference cancel IPC | 7.286 ms | `live-combined.json`, n=1 |
| Task token ack / worker quiescence | 0.008 / 6.219 ms | same |
| Rust task fence ack | true | same; zero unauthorized dispatches |
| Backend response drain observed by polling | 2043.032 ms | same |
| Stop IPC while real proposal and fixture confirmation active | 2.566 ms | same |
| Daemon stop socket ack | 1.313 ms | same; confirmation revoked |
| Direct proposal caller return | 2.577 ms | same |
| Backend response drain observed by polling | 1324.642 ms | same |
| Native typing / modifier-hold / mid-drag stop to last event | 8.210 / 10.723 / 11.582 ms | `native-stop.txt`, fixture-only |

Caller cancellation, worker quiescence, daemon fence acknowledgement and backend
response completion are separately measured. A complete server response and
successful follow-up support drained exchange completion. No independent CUDA
kernel trace or server-internal cancellation timestamp was captured. Physical
GPU termination latency is therefore unverified. Daemon acknowledgement does
not establish completion of native actions; the fixture input interrupt-to-last-
event measurements are separate. Each listed individual live sample has n=1
and its value is its observed maximum; percentiles are not population estimates.
The native test additionally reports 20/20 global stops, 20/20 clean normal exits
and 20/20 clean direct resource destruction on SIGKILL. Zero cancelled task
mutations and one authorized replacement dispatch were observed in each successful
nested scenario. The model controller's concurrency bound was independently
measured by mock transport and synthetic stress; the configured server slot
count is one. Concurrent GPU kernels were not directly instrumented.

## 8. Verification

| Command | Executed result |
|---|---|
| `./scripts/check` | Final post-health-fix run 874 Python passed, 344 Rust passed, 3 existing Rust ignored, zero failures. Earlier runs caught an obsolete callback assertion and a test setup race; both were corrected. `uv lock --check`, `cargo fmt --all --check`, build, workspace Clippy `-D warnings`, Ruff/check format, mypy (56 files) passed. |
| `uv run --frozen pytest agent/tests/test_runtime.py agent/tests/test_service.py agent/tests/test_model_admission.py agent/tests/test_llama_client.py agent/tests/test_bench_models.py -q --tb=short` | Earlier targeted 227, 155 and 164 passed. A subsequent 167 passed and one test setup race failed; the filter was corrected and the complete final suite passed. |
| `./scripts/test-session --timeout 600 -- ./scripts/test-native` | 8 fixture scenarios passed; missing-protocol rejection intentionally exercised. |
| `./scripts/test-session --timeout 400 -- ./scripts/test-stop` | Passed, real fixture input cancellation, timings above. |
| `./scripts/test-session --timeout 600 -- ./scripts/test-agent-service` | Baseline and hardened controlled model runs succeeded. |
| `PYTHONPATH=agent uv run --frozen python scripts/test-live-model-cancel --socket "$XDG_RUNTIME_DIR/skynet/llama.sock"` | Passed live existing model cancellation, response drain, follow-up and clean shutdown. |
| `SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service` | Successful combined real-model and nested Rust cancellation prior to the health-stop correction. Intermittent fail-closed `stale_target` errors prompted retries. The final attempt stopped at the structured Firefox launch with `stale_target`, zero executed actions and zero model calls, before the cancellation stage. See `live-combined-final-attempt.txt`. |
| `./scripts/test-session -- ./scripts/test-security` | Passed. Security harness selected 113 Python tests and Rust checks. See `security-summary.txt` for threat-matrix limitations. |

Three Rust tests intentionally ignored by ordinary cargo test require a disposable
Hyprland session: `live_fixture_gui_atspi_negative_origin_and_scrolled_bounds`,
`live_fixture_gui_atspi_tree`, `live_capture_reuses_connection_across_output_hotplug`.
The native harness ran its documented fixture scenarios. Baseline reproduction
runs show four failures each on the original code, eight in total. The sandbox
blocked socket creation for initial attempts; the actual tests and benchmarks
used approved local Unix socket access. Test logs and raw synthetic/real evidence
are indexed in `results/phase2.1.2/`. No skipped or failed run is counted as a pass.

## 9. Resource qualification and soak

`scripts/qualify-runtime` exercises actual agent socket status/cancel/stop/resume
and four concurrent task producers, two direct controller producers, healthy,
slow synchronous, slow asynchronous and failing observers, P2 and P4 floods,
queue rejection, repeated cancellations and periodic stop/resume. Controlled
runner exceptions and observer exceptions are injected. The transport and
desktop runner are simulated and bounded; the separate live tests establish
actual native/daemon/model behavior. Resource samples are collected once per
second, including process CPU time, RSS, threads, FDs, queue and model status,
registry and notification gap counts. A checkpoint is emitted each minute.

Initial 12.17 s development run completed 1,092 terminal handles, 377 cancel
acknowledgements, 672 admission rejections, 1,964 lane rejections, 26,998 healthy
and failing callback deliveries, 39 injected runner failures, maximum one
simulated exchange and one desktop runner, clean shutdown. The final 12.21 s
P2/P4 development run completed 1,029 terminal handles, 353 cancellation
acknowledgements, 644 admission rejections, 52 lane rejections, 44,320 healthy
and failing callback deliveries, 38 injected runner failures, 463 notification
gaps, no unresolved producers and clean service shutdown. Raw data in
`soak-development.json` and `soak-development-final.json`.

The initial qualification was deliberately interrupted at 2269.37 seconds
(37.82 minutes) after discovering the health-stop epoch race. It resolved
201,898 task handles, with no unexpected runtime failures before the intentional
KeyboardInterrupt, and reported a clean service shutdown. Raw interrupted
evidence is retained in `soak-pre-health-fix.json`. It does not qualify the
corrected implementation for the full hour.

**Final 60-minute qualification passed.** The corrected runtime ran for
3,600.307 s and reached a terminal state for all 322,359 submitted handles. It
recorded 109,486 cancellation acknowledgements, 358 stop/resume cycles, 198,098
admission rejections, 64,900 lane rejections and 9 guard blocks. Background model
requests produced 110,531 responses and 249,662 rejections or cancellations.
The harness recorded 13,601,117 healthy observer deliveries, 13,601,117
injected observer failures and 11,782 injected task failures. Peak concurrency
was one simulated model operation and one simulated desktop runner.
[Soak artifact](../results/phase2.1.2/soak-60min.json)

| Latency | n | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|
| Status IPC | 34,279 | 4.519 | 7.191 | 8.762 | 38.529 |
| Stop IPC (no daemon) | 358 | 5.238 | 12.483 | 16.444 | 19.240 |
| Cancel acknowledgement | 512 | 0.019 | 0.456 | 0.712 | 0.954 |
| Cancel completion | 512 | 1.195 | 2.282 | 3.859 | 5.208 |
| Loop lag | 512 | 0.753 | 2.070 | 3.921 | 7.799 |

Shutdown took 1.199 ms. The harness recorded zero unexpected failures, zero
unresolved producers and zero unresolved runtime workers. Service shutdown was
clean with zero unresolved clients, the model worker quiesced and no unconfirmed
backend termination.

Process resources before and after qualification were 50.14 → 68.57 MiB RSS,
1 → 1 threads, 4 → 5 file descriptors and 0.351 → 2,373.887 CPU seconds.
The harness retained 3,578 in-memory sample dictionaries, which contribute to
the 18.43 MiB RSS increase. Runtime-only RSS growth remains unquantified.

## 10. Remaining limitations and readiness criteria

- The daemon remains the source of authority. Safety requires generation fencing,
  explicit resume and fail-closed admission on unknown termination or stop ack.
- Same-UID clients can deliberately saturate the eight reserved control slots;
  independent Rust emergency stop remains available. Legacy clients that use
  the main socket do not obtain the reserved capacity.
- A transport failure with unknown native termination prevents further model
  admission until controlled backend recovery. Evidence consists of a bounded
  service request controller and llama-server single-slot configuration; physical
  GPU concurrency and kernel termination were not independently profiled.
- External noncritical callbacks can lose events and must reconcile snapshots;
  terminal history is bounded and noncooperative synchronous callbacks can delay
  clean shutdown (explicitly exposed). No safety requirement depends on delivery.
- Matched real-task performance has one comparable successful sample per version.
  More samples are required for a statistical real-task <5% latency gate.
- The 60-minute Phase 2.1.2 gate passed with the RSS caveat above. The eight-hour
  production soak remains outstanding.

## 11. Reproduction and verification commands

From the repository root, using the documented local model and an isolated nested
session. The archived baseline needs only the tracked source/fixtures and the
same installed dependencies and unchanged Rust binaries. Use the new regression
tests in the archived tree to reproduce the original failures.

```sh
git status --short
git rev-parse HEAD
./scripts/check
uv run --frozen pytest agent/tests/test_runtime.py agent/tests/test_service.py \
  agent/tests/test_model_admission.py agent/tests/test_llama_client.py \
  agent/tests/test_bench_models.py -q --tb=short
PYTHONPATH=agent uv run --frozen python scripts/bench-runtime \
  --tasks 50 --burst-events 200 --soak-seconds 2 --out results/phase2.1.2/runtime-after.json
PYTHONPATH=agent uv run --frozen python scripts/qualify-runtime \
  --out results/phase2.1.2/ipc-after.json
PYTHONPATH=agent uv run --frozen python scripts/qualify-runtime \
  --seconds 12 --out results/phase2.1.2/soak-development-final.json
PYTHONPATH=agent uv run --frozen python scripts/qualify-runtime \
  --seconds 3600 --out results/phase2.1.2/soak-60min.json
./scripts/test-session --timeout 600 -- ./scripts/test-native
./scripts/test-session --timeout 400 -- ./scripts/test-stop
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
PYTHONPATH=agent uv run --frozen python scripts/test-live-model-cancel \
  --socket "$XDG_RUNTIME_DIR/skynet/llama.sock"
SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" \
  ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
git diff --check
```

Baseline exact regression selection (new tests copied to the baseline archive):

```sh
uv run --frozen pytest agent/tests/test_runtime.py -q --tb=short -k \
  'async_submit_reports_phase_without_stream or resume_rejected_during_daemon_stop or slow_observer_cannot_block_healthy_observer or control_socket_survives_partial_execution_clients'
uv run --frozen pytest agent/tests/test_runtime.py agent/tests/test_llama_client.py \
  -q --tb=short -k 'service_model_clients_share_transport_admission or cancelling_phase_and_terminal_record_are_immutable or failed_stop_requires_new_successful_ack or task_notifications_have_state_revisions'
```
