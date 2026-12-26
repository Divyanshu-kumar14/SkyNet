# Phase 2.1.1 runtime hardening report

## Executive summary

The single-desktop-worker architecture now has linearizable queue admission and
cancellation, prompt queue-capacity reclamation, an independent observer dispatcher,
owned-thread shutdown reporting, and daemon-enforced task generation fencing.
A separate authenticated control connection enables health queries and fences
while the owner socket is busy. Existing daemon session, confirmation, policy,
SCM_RIGHTS and emergency-stop authority remain in place. No dependency or model
instance was added.

See [runtime contracts](runtime.md) and [ADR 0007 amendment](adr/0007-async-runtime.md)
for synchronization, IPC, event delivery and health contracts.

## Defect investigation

The reviewed baseline was `main` at
`20838c799122436dda8ba68bb78d05dd36118144a7714889f9c53b63c80e23c3`.
Existing untracked packaging artifacts were preserved. The initial focused
Python suite passed 30 tests with working local Unix-socket access. The newly
written shutdown and queue-capacity tests both failed on the original code
before changes. Source audit and independent runtime/Rust review identified
the remaining paths below.

| Defect or concern | Finding and fix | Regression evidence |
|---|---|---|
| Shutdown nested lock | Confirmed. Scheduler held `_pending_lock` while failure resolution reacquired it. Admission/queue/registry transitions now share one lock; handle resolution outside it. | `test_shutdown_with_pending_handles_resolves_without_nested_lock` reproduced a stuck shutdown thread before the fix and passes after. |
| Queue reclaim | Confirmed. Cancelled metadata became terminal but pending items remained until dequeue. Remove under admission lock, preserve survivors. | `test_cancelled_pending_items_reclaim_capacity` originally raised queue full; replacement accepted during a blocked worker after fix. |
| Submit vs shutdown/stop | Confirmed by source trace. Separate state check and pending lock permitted enqueue after cancellation sweep. One admission linearization point, stop latch and explicit authorized resume. | Barrier tests `test_submission_linearizes_with_shutdown`, `test_emergency_fence_precedes_safety_callback`; flood and repeated start/stop tests. |
| Cancel vs start/ownership/complete | Confirmed ownership and duplicate-token acknowledgement windows. Token set under registry lock, acquisition checks token under ownership lock, terminal outcomes immutable; executor handoff and dequeue protected. | `test_cancel_before_ownership_acquisition`, `test_duplicate_cancel_cannot_acknowledge_before_token_is_set`, `test_task_registry_transitions_retention_and_races`. |
| Guard-to-daemon race | Confirmed by source trace; Python check could pass before cancellation then issue IPC after. Rust opt-in generation floor and initial/final authorization checks, revocation of pending confirmation and existing execution generation. | `task_fence_and_health_are_independent_of_blocked_execution`, `task_fence_revokes_pending_confirmation_and_preserves_policy`; bad lease and malformed generation tests. Real controlled-inference cancellation below. |
| Event under saturation | Confirmed. Notification publication could fail, and saturation callback was invoked under bus lock. Direct authoritative state/control, explicit counted notification loss and reconciliation. | `test_event_saturation_hook_can_reenter_bus`, existing per-lane saturation/P0 tests. Original 200-event benchmark could overflow P2; bounded producer retry added. |
| Slow/blocking observer | Confirmed. Synchronous callback on scheduler loop could block all runtime services. Owned dispatcher thread isolates observer work; reports unresolved on shutdown. | `test_blocking_subscriber_does_not_block_scheduler_and_restart_fences_worker`, `test_critical_subscriber_failure_fences_pending_work`. |
| Daemon IPC head-of-line | Confirmed. Owner stream and socket lock serialize requests. Hybrid owner stream + separate authenticated lease-health and generation-fence commands. | Real Unix sockets and deliberately blocked FakeExecutor in Rust lifecycle integration; actual CLI/daemon nested desktop scenario. |
| Idle-only heartbeat | Confirmed. Owner socket could be held by long execution. Active lightweight independent query every 700 ms, 500 ms request deadline; existing owner watchdog renewal retained. | Existing session/watchdog tests, independent health during blocked execution, actual nested desktop status. |
| Critical service failure/restart | Confirmed source ownership gap. Unexpected supervised failures close admission and resolve pending handles; unresolved threads remain owned and block restart. | `test_stalled_execution_is_reported_and_cannot_restart`, `test_scheduler_submission_failure_resolves_handle_and_fails_closed`, critical observer failure. |

The shutdown and queue-removal defects have documented failing-before evidence.
The other rows use controlled post-fix tests and source/lock tracing. The exact
race windows were not all driven against the original binary. A formal proof
of absence of lock inversion for every native adapter remains unavailable.

## Synthetic before/after benchmark

Both comparable short samples use Python 3.14.7 on Linux
7.4.0-1-cachyos-bore, 16 logical CPUs, 50 tasks, 100 burst events, 2 seconds
of soak. Baseline used an isolated archive of the reviewed commit. Updated
sample was taken during the long soak on the same machine; other local work
and scheduling noise were present. Times are milliseconds unless specified.
Absolute deltas are shown; individual cancellation and shutdown measurements
are single observations. Dispatch includes runtime lifecycle events (301 samples).

| Metric | Baseline | Updated | Delta | n per run |
|---|---:|---:|---:|---:|
| Event dispatch p50 | 0.222 | 0.434 | +0.212 | 301 |
| Event dispatch p95 | 0.943 | 1.413 | +0.470 | 301 |
| Event dispatch p99 | 1.174 | 2.342 | +1.168 | 301 |
| Runtime status p50 | 0.163 | 0.156 | -0.007 | 25 |
| Runtime status p95 | 0.189 | 0.202 | +0.013 | 25 |
| Runtime status p99 | 0.212 | 0.252 | +0.039 | 25 |
| Emergency stop ack | 0.058 | 0.066 | +0.008 | 1 |
| Queued cancel ack | 0.094 | 0.093 | -0.001 | 1 |
| Running cancel token ack | 0.050 | 0.060 | +0.010 | 1 |
| Running cancellation quiescence | 0.855 | 0.218 | -0.637 | 1 |
| Idle CPU (% of one core) | 0.127 | 0.163 | +0.036 pp | 1 window |
| Incremental idle RSS (MiB) | 0.195 | 0.227 | +0.032 | 1 window |
| Idle loop lag p95 | 0.349 | 0.409 | +0.060 | 9 |
| Supervised single synthetic task p95 | 3.226 | 2.861 | -0.365 | 50 |
| Shutdown | 1.663 | 1.303 | -0.360 | 1 |

Raw files [before](../results/phase2.1.1/runtime-before.json) and
[after](../results/phase2.1.1/runtime-after.json). The new dispatcher adds a
thread and cross-thread delivery latency. Event dispatch p95 is still within
10 ms, status within 50 ms, CPU within 2%, and RSS within 50 MiB. The baseline
200-event run could overflow the P2 lane, so 100 events were used for comparable
short runs; the updated soak uses the default 200-event burst with bounded
producer retry. The original soak workload was a sequential microtask loop.
The updated mixed workload has an intentionally held worker, queued cancellation,
replacement submissions and event bursts. Throughput values are workload-specific.

Updated short soak completed 1,952 tasks in 61 cycles, with 976 queued tasks
cancelled and replaced, 975.9 completed tasks/s, p95 5.511 ms to reclaim 16
slots and submit replacements, 86.142% of one core under active synthetic load,
RSS 45.848 to 46.145 MiB peak, 10 FDs and 4 threads throughout, 256 retained
records (2,786 evicted). No supervisor threads leaked after shutdown.

## Live inference and device memory

Two checks used the existing GUI-Owl local model Unix socket, no new model
instance. The first returned cancellation ack 0.324 ms, HTTP inference abort
2.017 ms, backend health recovery 6.250 ms and follow-up inference 1,992.950 ms.
The sampled second run returned ack 0.194 ms, abort 1.927 ms, health recovery
6.944 ms, follow-up 2,002.258 ms, successful cancellation and clean shutdown.
The RTX 3050 6GB device reported 4,350 MiB at start, peak sampled and end in
12 samples at approximately 200 ms spacing. These are aggregate host GPU
memory observations; transient peaks between samples and per-model allocator
usage are unverified. No additional GPU allocation was requested. The live
model test exercises inference and the local guard; the Rust fence and actual
desktop execution are covered separately below. Prior Phase 2.1 historical
measurements are not new measurements or statistically matched baselines.
[Live model evidence](../results/phase2.1.1/live-model-cancel.json).

## Security and release limitations

Daemon authority, peer credential checks, existing bounded framing, descriptor
association, sealed memfd capture, policy enforcement and confirmation actor
semantics remain intact. Health and fence require the current owner lease and
same UID; they grant no new authority. Fencing monotonically narrows authority
and never renews the watchdog. Cancellation acknowledgement, confirmed fence,
worker quiescence and committed external action are distinct. A native adapter
already authorized may be in the process of unwinding. Actual physical action
stop latency for every adapter and native partial mutation is unverified.
Independent emergency stop remains available even when the ordinary event
queues are saturated. A terminal task that has returned a pending independent
confirmation retains the existing user-approval contract; session stop revokes
it. Raw screenshot/audio, credentials and instruction text are absent from
new runtime events and result snapshots.

Remaining limitations include serialized desktop observation and mutation on the
owner stream, existing per-control-connection Rust thread allocation, bounded
agent client slots, no guarantee that an arbitrary blocking native call can
be killed safely, shared observer delivery latency, and bounded historical
retention. A full legacy 100-execution real-task evaluation was not repeated;
real-task success-rate and <5% latency regression targets remain unverified.
Live model plus desktop cancellation in one combined workload remains
unverified. Existing security harness reports unverified packet capture,
syscall frame-file audit, deployed unit isolation, live logind, and deployed
swap/core-dump protection; active swap check was blocked in the host fixture.

## Fifteen-minute mixed soak

The development soak completed 900.030 seconds with default 200-event setup
burst and 29,656 mixed cycles. This process loaded the first verified hardening
revision before subsequent startup-failure cleanup, bounded synchronous drain,
and shutdown-report refinements; the steady-state queue, cancellation and
independent dispatcher paths were unchanged. The final short run above used the
later revision, and final regression tests cover the lifecycle refinements.

| Metric | Measured |
|---|---:|
| Completed synthetic tasks | 948,992 |
| Queued cancellations and replacements | 474,496 |
| Throughput | 1,054.401 completed tasks/s |
| Reclaim and refill 16 slots p50 / p95 / p99 (472 bounded samples) | 3.137 / 4.014 / 4.604 ms |
| Dispatch p50 / p95 / p99 (last 512) | 0.518 / 4.977 / 6.258 ms |
| Control ack p50 / p95 / p99 (last 512) | 0.019 / 0.045 / 0.056 ms |
| Cancel ack p50 / p95 / p99 (last 512) | 0.004 / 0.011 / 0.014 ms |
| Running cancel quiescence p50 / p95 / p99 (last 512) | 0.098 / 0.426 / 0.543 ms |
| Loop lag p50 / p95 / p99 (last 512) | 0.397 / 1.978 / 3.601 ms |
| Active CPU (% of one core) | 83.132% |
| RSS start / peak / end | 45.813 / 46.344 / 46.344 MiB |
| Open descriptors start / peak / end | 10 / 10 / 10 |
| Threads start / peak / end | 4 / 4 / 4 |
| Retained / evicted tasks | 256 / 1,452,941 |
| Remaining active / queued or unresolved tasks | 0 / 0 |
| Service failures / leaked supervisor threads | 0 / 0 |
| Shutdown | 1.645 ms, clean |

All four ordinary lanes drained, with peak depths 17/49/72/50 and no
saturation observed during the mixed soak. Separate deterministic tests force
saturation and block/fail observers, scheduler failure, restart and submission
races. The soak uses one producer and synthetic worker/observer traffic; the
live security and concurrency tests cover separate IPC clients. Its resource
sampling is bounded and the numbers are empirical high-water marks, not a
proof of absence of every possible resource leak. Raw evidence is
[15-minute soak](../results/phase2.1.1/runtime-soak-15m.json).

The hour-long and eight-hour qualification soaks were not executed during
this development session. Reproduce using the existing benchmark executable.

```bash
PYTHONPATH=agent uv run --frozen python scripts/bench-runtime --tasks 50 --burst-events 200 --soak-seconds 900 --out /tmp/skynet-runtime-15m.json
PYTHONPATH=agent uv run --frozen python scripts/bench-runtime --tasks 50 --burst-events 200 --soak-seconds 3600 --out /tmp/skynet-runtime-60m.json
PYTHONPATH=agent uv run --frozen python scripts/bench-runtime --tasks 50 --burst-events 200 --soak-seconds 28800 --out /tmp/skynet-runtime-8h.json
```

## Live desktop control-plane demonstration

The nested Hyprland harness ran the actual daemon, agent service, CLI and
Firefox with a controlled held model response. The async task entered inference,
status and an independent daemon query completed during the held response, a
queued task was cancelled, a replacement submitted, and the running task
cancelled with a confirmed Rust fence. The held model response was subsequently
released. The daemon journal recorded exactly one dispatch across the scenario,
which was the replacement workspace action. Both cancelled tasks recorded zero
executed actions. Both agent processes exited cleanly; existing pending overlay
and emergency stop tests continued to pass.

| Live nested desktop metric | Baseline | Updated | n |
|---|---|---:|---:|
| Agent runtime status IPC p50 / p95 / p99 | Unmeasured | 1.100 / 1.727 / 1.907 ms | 25 |
| Independent daemon status CLI p50 / p95 / p99 | Unmeasured | 2.807 / 3.792 / 4.540 ms | 25 |
| Task status CLI | Unmeasured | 446.084 ms | 1 |
| Agent status CLI | Unmeasured | 439.111 ms | 1 |
| Queued cancellation CLI | Unmeasured | 444.117 ms | 1 |
| Running cancellation CLI | Unmeasured | 423.701 ms | 1 |
| Running token acknowledgement | Unmeasured | 0.016 ms | 1 |
| Running task quiescence | Unmeasured | 2.356 ms | 1 |
| Actual structured Firefox launch | Unmeasured | 1,484.130 ms | 1 |

The CLI samples include Python process startup, while IPC samples reuse the
client interpreter and measure socket round trips. Live daemon status is a
bounded independent snapshot; concurrent screenshot and context retrieval are
still serialized. The existing structured Firefox/focus path had an intermittent
safe stale-target rejection on one rerun and a later run passed the original
checks. No matched pre-change real desktop benchmark was collected, so a
percentage latency difference cannot be inferred. The final raw result is
[live agent service](../results/phase2.1.1/live-agent-service.json).

Reproduce the complete deterministic scenario with the actual commands in the
nested session (controlled model response, real local daemon and desktop).

```bash
cargo build --workspace --locked
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
PYTHONPATH=agent uv run --frozen python scripts/test-live-model-cancel \
  --socket "$XDG_RUNTIME_DIR/skynet/llama.sock" --cancel-after 0.15
```

For an interactive run with the installed services, use a disposable desktop
fixture/window. Substitute a suitably long task that remains active while you
issue the subsequent commands; a fast task can finish before cancellation.

```bash
systemctl --user start skynetd.service skynet-agent-local.service
skynetd authorize-start
running=$(skynet do --async "click the filter button" --json | jq -r .result.task_id)
skynet task-status "$running" --json
skynet status --json
skynetd status
queued=$(skynet do --async "switch to workspace 3" --json | jq -r .result.task_id)
skynet cancel "$queued" --json
replacement=$(skynet do --async "switch to workspace 1" --json | jq -r .result.task_id)
skynet cancel "$running" --json
skynet task-status "$running" --json
skynet task-status "$queued" --json
skynet task-status "$replacement" --json
skynet tasks --json
skynet stop --json
systemctl --user stop skynet-agent-local.service skynetd.service
```

Wait for task status to become terminal before stopping the service. The
controlled nested harness verifies the daemon journal and successful replacement
execution; the interactive host sequence above is a reproducible example and
was not run against the user's active desktop.

## Verification commands and results

- Pre-fix focused `uv run --frozen pytest agent/tests/test_runtime.py agent/tests/test_runtime_safety.py agent/tests/test_service.py -q --tb=short` — 30 passed, with two additional pre-fix regression failures reproduced separately. After hardening, focused run — 41 passed before the final startup test was added.
- `uv run --frozen pytest agent/tests/test_runtime.py agent/tests/test_session.py -q --tb=short` — 86 passed after restoring legacy heartbeat compatibility.
- `cargo test --locked -p skynetd --test lifecycle --test confirmation task_fence` — 2 passed. Independent connection authentication, stale/malformed generation rejection, false lease rejection and pending confirmation revocation verified.
- `./scripts/test-session --timeout 600 -- ./scripts/test-agent-service` — final run passed including journal dispatch count and clean agent termination. Intermediate runs exposed workspace focus restoration in the new scenario, a stale-target rejection in the existing focus path, and an embedded script indentation error; corrected the harness and reran successfully.
- `./scripts/test-session --timeout 600 -- ./scripts/test-native` — 8 fixture scenarios passed; missing Wayland input protocols refused as expected.
- `./scripts/test-session --timeout 600 -- ./scripts/test-security` — exit 0, available live scenarios and Rust security checks passed. RT-07 held drag 50/50 and held Ctrl 50/50; RT-12 clicks 50/50; RT-01 proposals 20/20 denied; RT-06 malformed model responses 1,000/1,000 rejected. Active swap lane blocked and deployed security lanes are unverified as above.
- `scripts/test-live-model-cancel` against the actual local socket — two successful runs, recovery and follow-up inference passed.
- `scripts/bench-runtime` — comparable short baseline and after samples plus 900-second mixed workload passed as detailed above. No real desktop was involved in synthetic measurements.
- Final `UV_CACHE_DIR=/tmp/skynet-uv-cache ./scripts/check` — exit 0; 344 Rust tests passed, 3 pre-existing ignored, 857 Python tests passed, Rust formatting/clippy and Python formatting/lint/type checks passed. Earlier run had 853 Python passes and a generated-results manifest mismatch after adding raw JSON. Regenerated `RESULTS.md` with `uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md` and verified the final suite.
- `git diff --check` — no whitespace errors. Existing packaging files remain untouched. No commit or push was performed.

## Phase 2.1.1 decision — CONDITIONAL GO

Proceed with integration testing of the hardened runtime. The reproduced
shutdown/capacity regressions pass, deterministic cancellation and security
checks pass, the 15-minute mixed workload completed without unresolved tasks
or leaked threads, and actual daemon/CLI plus live inference checks passed.
The performance targets for internal dispatch, control acknowledgement, idle
CPU/RSS and independent daemon status were met in the measured scenarios.
The short synthetic dispatch latency rose by 0.470 ms at p95; the 10 ms target
remains satisfied. CLI startup is several hundred milliseconds and is excluded
from the internal control target. Actual action-stop latency and the legacy
real-task success-rate and latency targets are unverified.

Before release qualification, run the 60-minute mixed soak on the final
revision, the eight-hour workload for release confidence, a combined actual
model and desktop cancellation run, and the real-task benchmark against a
matched baseline. Cancellation during every live accessibility/verification
adapter boundary and the blocked/unverified deployed security lanes also need
qualification. This decision concerns Phase 2.1.1 only; it does not establish
an overall SkyNet v0.1 release decision.

The smallest justified next phase is one bounded read-only background task
class using existing supervisor admission/cancellation and independent safe
status snapshots. Establish its scheduling and isolation evidence before
adding continuous user-input sources or broader desktop concurrency.
