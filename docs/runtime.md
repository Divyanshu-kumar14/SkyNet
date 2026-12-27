# SkyNet asynchronous runtime (Phase 2.1.2)

This document describes the implemented Phase 2.1.2 runtime under
`agent/skynet_agent/runtime/` and its integration into `AgentService`,
`AgentSession`, and `VisualLoop`. Design rationale and rejected alternatives are
recorded in [docs/adr/0007-async-runtime.md](adr/0007-async-runtime.md).

## 1. Architecture

```mermaid
flowchart LR
    CLI["skynet CLI / IPC clients"] -->|"Unix socket (SO_PEERCRED)"| SVC["AgentService (bounded client threads)"]
    SVC -->|"agent.stop (P0 bypass)"| P0["Emergency Stop Fence + daemon control/stop sockets"]
    SVC -->|"agent.do / submit / continue / cancel / status"| SUP["AgentSupervisor (asyncio.TaskGroup thread)"]
    SUP --> BUS["EventBus (owned dispatcher thread, bounded lanes)"]
    SUP -->|"lease-authenticated health/fence"| DAEMON
    SUP --> REG["TaskRegistry (authoritative state machine)"]
    SUP --> OWN["DesktopOwnership (monotonic lease)"]
    SUP -->|"ThreadPoolExecutor(max_workers=1)"| EXEC["AgentSession + VisualLoop"]
    EXEC -->|"execution_guard + JSONL/memfd"| DAEMON["skynetd (authoritative policy & serializer)"]
    DAEMON --> WAYLAND["Hyprland / Wayland"]
```

| Module | Responsibility |
|---|---|
| `agent/skynet_agent/runtime/events.py` | Immutable typed `RuntimeEvent`, `EventPriority` (`P0`–`P4`), `EventBus`, bounded priority queues, lossy `P4` coalescing/drop-oldest, independent `P0` bypass |
| `agent/skynet_agent/runtime/tasks.py` | Authoritative `TaskRegistry` state machine (`created`–`failed`), `CancellationToken` (thread event + zero-poll `asyncio.Event` hooks), `DesktopOwnership` monotonic lease |
| `agent/skynet_agent/runtime/observability.py` | Thread-safe bounded `RuntimeMetrics` reusing `skynet_agent.eval.metrics.percentile_summary` |
| `agent/skynet_agent/runtime/supervisor.py` | `AgentSupervisor`: `asyncio.TaskGroup` owning task scheduler, lag monitor, heartbeat; independent dispatcher thread, single execution worker, bounded startup/shutdown |
| `agent/skynet_agent/service.py` | Keeps `JsonlConnection` + `SO_PEERCRED` + `SCM_RIGHTS` and existing ops; wires `AgentSupervisor` for `start()`/`stop_serving()` with inline fallback when `start()` is not called |
| `agent/skynet_agent/session.py` / `loop.py` / `decide.py` | Optional `cancel_event`, `execution_guard`, and `register_model_cancel` hooks for task-level cancel without pausing the whole session |

`skynetd` remains the authoritative execution-policy gate, confirmation broker,
compositor serializer (`ServerState.executing`), and independent stop receiver
(`control.sock`, `skynet-stop.sock`). Supervised sessions opt into task generation
validation using `session.start {"task_fencing": true}`; legacy direct sessions
retain their existing protocol contract.

## 2. Event system and delivery semantics

All internal events use frozen slotted `RuntimeEvent` envelopes (`schema_version=1`)
with `event_id`, `event_type`, `priority`, `source`, `correlation_id`,
`task_id`, `causation_id`, `monotonic_ns`, `wall_time_ns`, optional
`coalesce_key` (`P4` only), and typed frozen dataclass payloads. Raw
screenshots, audio buffers, credentials, full instructions/prompts, and
unrestricted dicts are prohibited in event payloads.

| Priority | Default Events | Capacity | Overflow Behavior |
|---|---|---:|---|
| `P0_SAFETY` | `EMERGENCY_STOP_REQUESTED`, `SHUTDOWN_REQUESTED` | Bypass | Executes synchronously on caller thread against registered safety handlers; never queued behind `P1`–`P4` |
| `P1_CONTROL` | `USER_CANCELLATION_REQUESTED`, `USER_INTERRUPT_REQUESTED`, `TASK_CANCELLATION_REQUESTED` | `64` | Raises `EventQueueFullError` (no silent drop) |
| `P2_USER` | `USER_REQUEST_RECEIVED`, `USER_MESSAGE_RECEIVED` | `128` | Raises `EventQueueFullError` (no silent drop) |
| `P3_LIFECYCLE` | `TASK_*`, `ACTION_*`, `VERIFICATION_COMPLETED`, `SERVICE_*` | `512` | Raises `EventQueueFullError` (no silent drop) |
| `P4_TELEMETRY` | `RESOURCE_PRESSURE_DETECTED` | `256` | Explicitly lossy: keyed entries coalesce to latest state; overflow drops oldest |

**Delivery contract:**

| Category | Events or acknowledgement | Delivery |
|---|---|---|
| Authoritative control | `EMERGENCY_STOP_REQUESTED`, `SHUTDOWN_REQUESTED` | Direct state transition and P0 synchronous safety handlers; daemon stop is independent. |
| Recoverable notifications | `USER_*`, `TASK_*` except progress, `ACTION_*`, `VERIFICATION_COMPLETED`, `SERVICE_*` | Publish after the authoritative operation; bounded lanes reject on saturation. Supervisor counts rejection and consumers reconcile against registry, status or daemon/journal results. |
| Required execution acknowledgement | Task submission/cancel reply, task handle outcome, action/confirmation reply | Direct IPC or handle resolution, never dependent on an event subscriber. |
| Latest state | `TASK_PROGRESS_UPDATED`, runtime/task snapshots | Registry snapshot is authoritative; notification may be missed. |
| Lossy telemetry | `RESOURCE_PRESSURE_DETECTED` and explicit P4 observations | Coalesce or drop oldest; counters expose loss. |

FIFO within each lane applies to enqueued events. Cross-lane and concurrent
publishers have no total ordering. Task lifecycle and progress events carry the
monotonic revision of their authoritative task snapshot. Consumers must ignore
older state revisions and reconcile against `agent.task_status` or `agent.tasks`
when a revision is skipped or `notification_gap_count` increases. Cancellation
requests are advisory control notifications; the registry reports the current
state. Terminal outcomes are recoverable while retained in the bounded registry
(256 records by default). A missing/evicted record means the outcome is unknown
through status IPC; the original task handle and journal retain their existing
contracts. There is no durable event cursor. Safety handlers
are trusted internal callbacks; P0 events are never delivered via the ordinary
subscriber queue. Non-critical subscriber errors are counted; critical failures
close admission and trigger fail-closed stop. Noncritical observers have separate
bounded 256-event mailboxes and lazy workers, with at most 16 subscriptions or
still-live retired observers. Mailbox overflow disconnects the consumer and
increments `subscriber_overflows` and `notification_gap_count`. Re-subscription
requires snapshot reconciliation. Removal cancels a cooperative asynchronous
callback; an already running synchronous callback may still finish. Trusted
critical callbacks remain inline on the dispatcher. Saturation
hooks and subscriber callbacks execute outside the bus lock and may reenter it.
The bounded dispatcher drains fair slices (8/4/4/2), sleeps when idle, and is
reported unresolved if a callback fails to return within shutdown's deadline.

## 3. Task lifecycle and desktop ownership

`TaskRegistry` is the single authoritative owner of task state under one lock:

- `created` → `queued` | `running` | `cancelling` | `cancelled` | `failed`
- `queued` → `running` | `cancelled` | `failed`
- `running` → `cancelling` | `completed` | `failed`
- `cancelling` → `cancelled` | `completed` (`cancel_outcome="already_completed"`) | `failed`
- `cancelled`, `completed`, `failed` are strictly terminal and immutable.

Duplicate `cancel_task()` calls are idempotent. Bounded retention
(`max_retained_tasks=256`, `max_non_terminal_tasks=max_queued_tasks + 1`)
evicts the oldest terminal records first and never drops active or queued tasks.

`DesktopOwnership` issues a monotonic `(task_id, generation)` lease acquired
by the single-worker executor and released in `finally`. Cancelled queued items
are removed immediately, preserving the order of survivors and reclaiming
admission capacity. Queue admission, dequeue, start transition, emergency stop
and shutdown serialize under the supervisor state lock. This is the admission
linearization point. Cancelled and terminal records cannot be restarted.

### Lock ownership

- Supervisor lifecycle lock serializes start/shutdown. Supervisor state lock
  owns admission, pending deque and active identity; it may acquire registry,
  then cancellation-token lock. A cancellation acknowledgement observes a
  tripped token. No handle resolution, notification, or socket RPC runs under
  the supervisor state lock. Worker submission under the lock establishes
  ownership of the dequeued item before shutdown can observe it.
- Desktop ownership has its own condition; acquisition validates the token
  inside the condition. No token operation takes ownership or supervisor locks.
  Worker code checks token plus lease before proposing. Registry and ownership
  snapshots are independently consistent.
- Event bus locks cover lanes, counters, and subscriber snapshots only. Hooks,
  notifications and subscriber invocation occur outside that lock.
- Service `_do_lock` serializes ordinary execution/idle owner heartbeat;
  `_control_lock` protects references, session flags and monotonic stop epochs.
  It can close supervisor admission and pause the model controller; neither
  acquires the service control lock in reverse. Do not wait for a
  worker or owner socket under `_control_lock`. Owner socket lock serializes
  JSONL/SCM_RIGHTS exchanges; the task control exchange uses its own socket.
- Rust state lock owns session, generation, confirmation and executing state.
  Fence raises the generation floor and cancels existing guarded execution
  under this lock; journal flushing and capture wake occur afterward. Executor
  and capture operations run outside the state lock. Existing executor token
  cancellation can be called under state lock and does not call back into it.

## 4. Cancellation and emergency stop

1. Cancel request transitions registry state and trips the token under the
   admission lock. Queued cancellation resolves its handle and reclaims capacity.
2. Active cancellation sends `task-fence <session> <lease> <generation>` over
   the independent, same-UID daemon control socket with a 500 ms deadline.
   `action_fence_confirmed=true` means Rust raised its cancellation floor and
   invalidated relevant existing execution/confirmation authority. `null` means
   no daemon acknowledgement was obtained (including synthetic backends), and
   `false` means failure; the service aborts the owner transport and fails closed.
3. The opt-in Rust session rejects missing, cancelled and older generations
   before proposal work and at final authorization. An older duplicate fence
   cannot invalidate a newer task. The daemon's existing execution token,
   observation generation, policy and confirmation checks still apply.
4. The worker unwinds, releases ownership, and resolves its handle from the
   terminal registry outcome. `cancel_complete_ms` measures request to worker
   quiescence; terminal state is immutable. `in_flight_at_cancel` denotes a
   running task and may include inference or verification. An already committed
   action or already completed task can retain a successful outcome.

A Python execution guard narrows local dispatch but has a check-to-dispatch
race; only the daemon generation fence is authoritative across IPC. Fence
acknowledgement prevents fresh authorization for the cancelled generation.
An already authorized adapter/native action may be unwinding; the fence cannot
reverse any committed external side effects. Explicit user-confirmed operations
that have already left a terminal task retain the existing confirmation contract;
`skynet stop` independently revokes outstanding confirmations. Native inference
may continue after the caller cancels. All service-created local VLM clients
share one bounded admission controller (one active exchange, 32 waiters).
Foreground inference receives up to three turns before a waiting standalone
proposal. Cancellation releases queued capacity immediately; an active exchange
retains its permit until its response drains. A transport failure with uncertain
backend termination fences future admission until controlled recovery. HTTP
response drain is distinct from GPU-kernel profiling. Late results cannot acquire
execution authority. Emergency stop latches admission and cancels queued/active
work before invoking daemon stop sockets, including on audit failure. A resume
requires explicit authorization, no unresolved active task, the current control
epoch and a completed successful stop acknowledgement.

## 5. IPC operations (`agent.sock`, `agent.ctl`)

Existing operations (`agent.do`, `agent.propose`, `agent.stop`, `agent.resume`,
`agent.continue`, `agent.status`) retain their contracts. `agent.status` adds
a sanitized `runtime` field. New Phase 2.1 thin IPC operations:

| Op | Payload | Behavior |
|---|---|---|
| `agent.submit` | Same as `agent.do` | Non-blocking enqueue; returns `{task_id, correlation_id, generation, state: "queued"}` or `service_busy` when full |
| `agent.cancel` | `{"task_id": str, "reason"?: str}` | Idempotent cancellation token acknowledgement plus separate daemon fence result (`action_fence_confirmed`) |
| `agent.task_status` | `{"task_id": str}` | Sanitized task snapshot (no instruction/screen/secrets) |
| `agent.tasks` | `{"limit"?: 1..256}` | Bounded recent task list + registry counts |
| `agent.runtime_status` | `{}` | Queue depths, saturation, loop lag, ownership, metrics, shutdown state |

The same-UID control listener reserves eight connections for status, tasks,
task status, cancellation, stop and resume, independently of the 32 ordinary
connections. It accepts only these operations, uses a 64 KiB request bound,
and both listeners enforce an absolute five-second request read deadline.
Current clients route control requests to the reserved listener and fall back
to `agent.sock` when connecting to an older service. The legacy main-socket
control path remains compatible but shares ordinary capacity. The Rust stop
socket remains independent of both agent listeners.

Thin CLI wrappers expose these operations directly:

- `skynet do --async "<instruction>"` (calls `agent.submit`)
- `skynet cancel <task_id> [--reason <str>]` (calls `agent.cancel`)
- `skynet tasks [--limit 1..256]` (calls `agent.tasks`)
- `skynet task-status <task_id>` (calls `agent.task_status`)

## 6. Startup, shutdown, and failure handling

- Startup waits for scheduler readiness, owns the dispatcher, and binds the
  agent socket before advertising readiness. A prior unresolved worker prevents
  restart. Failed startup unwinds the supervisor.
- Ordinary task exceptions yield failed outcomes. Unexpected scheduler/dispatcher
  exit or critical subscriber failure closes admission, cancels queued work,
  triggers independent fail-closed stop, and marks runtime failed.
- Active heartbeat checks run every 700 ms on an independent worker. Existing
  owner heartbeats renew the watchdog only after session authorization; the idle
  owner heartbeat has a 1 s socket bound. Lease-authenticated `task-health`
  checks connectivity, expiration and paused state within a 500 ms socket
  deadline and never renew the lease or capture the desktop. A healthy daemon
  query does not imply healthy inference. `agent.status.daemon_health`, runtime
  `running`/`failed`, active task phase and backend health checks expose these
  signals independently. A stalled owner/daemon is detected on the next
  heartbeat plus the request deadline (approximately 1.2 s active, subject to
  OS scheduling); failures close admission and stop the session.
- Shutdown closes admission and cancels all work, resolves queued handles
  outside the state lock, fences active authority, then joins owned threads
  against one supervisor deadline. The report contains `clean`, unresolved
  tasks/services, `action_fence_confirmed` and elapsed time. A stuck native
  worker or subscriber is retained and prevents restart; retry cleanup after
  it actually returns. Agent service also bounds its client-thread joins and
  attempts owner session close within a socket timeout.

## 7. Historical Phase 2.1 benchmark evidence (synthetic in-process)

Historical results captured before Phase 2.1.1 with `PYTHONPATH=agent uv run --frozen python scripts/bench-runtime --tasks 50 --burst-events 200 --soak-seconds 2.0`
on Python `3.14.7`, Linux `7.4.0-1-cachyos-bore`, 16 logical CPUs (no GPU or
live compositor involved):

| Metric | Measured | Target | Status |
|---|---|---|---|
| Event burst dispatch (`n=401`) | `p50 0.100 ms`, `p95 0.320 ms`, `p99 0.392 ms` | `p95 < 10 ms` | Met |
| Control `status_snapshot()` during slow task (`n=25`) | `p50 0.221 ms`, `p95 0.240 ms`, `p99 0.274 ms` | `p95 < 50 ms` | Met |
| Emergency stop ack under P4 flood | `0.048 ms` | `< 100 ms` | Met |
| Cancel ack vs quiescence (running wait) | `0.137 ms` ack / `0.236 ms` quiescence | Separated | Met |
| Queued task cancel ack | `0.085 ms` | Immediate | Met |
| Idle CPU overhead | `0.194%` of 1 core | `< 2%` | Met |
| Idle RSS delta | `0.254 MiB` | `< 50 MiB` | Met |
| 2 s soak (`4,996` tasks) | `retained 256 / 256` (`4,793` evicted), `p95 0.453 ms` lag, `0` leaked threads | Bounded / clean | Met |
| Single synthetic task latency (`n=50`, zero I/O) | Direct `p50 1.000 ms` / `p95 1.441 ms` vs supervised `p50 1.884 ms` / `p95 2.467 ms` | `< 5%` | **Missed on zero-I/O micro-tasks (`+0.88 ms`, `+88%`); `< 0.06%` on ~1.5 s real tasks** |

**Historical live `llama-server` cancellation check** (`PYTHONPATH=agent uv run --frozen python scripts/test-live-model-cancel --socket "$XDG_RUNTIME_DIR/skynet/llama.sock" --cancel-after 0.15`, pinned `GUI-Owl-1.5-4B-Instruct` on RTX 3050): `cancel_ack_ms: 0.21`, `abort_return_ms: 2.546`, `model_decision_cancelled: true`, `guard_blocked_after_cancel: true`, `healthy_after_cancel: true` (`health_recovery_ms: 6.436`), `followup_ok: true` (`followup_ms: 1994.296`), `shutdown_clean: true`.

## 8. IPC concurrency and limitations

The daemon still processes JSONL and SCM_RIGHTS sequentially on each owner
stream; the bounded control path uses separate authenticated connections. This
hybrid preserves descriptor/frame association and session authority with no
request multiplexing or new broker.

| Operation | Path and consistency |
|---|---|
| Agent status, tasks, queued cancellation | Agent control IPC and registry snapshots independent of desktop work. |
| Daemon status, lease health | Independent control socket; short state snapshot, no desktop I/O or watchdog renewal. |
| Task fence, emergency stop | Independent control/stop sockets; generation/lease checks and existing stop authority. |
| Desktop context, screen capture | Owner stream, existing capture generation/freshness checks; serialized with that stream's operations. No concurrent screenshot/context consistency guarantee. |
| Mutation, confirmation, session lifecycle | Owner stream and existing daemon serializer/policy; independent authorized confirmation actor and stop remain intact. |
| Long execution/verification/inference | Single desktop worker; read-only state and stop independent. Native or adapter operations may take time to unwind. |

Both listeners bound connection threads independently. Same-UID callers can
still exhaust the reserved control listener itself; its read deadline bounds
incomplete requests and the independent daemon stop socket remains available.
Service-created local model operations are serialized; standalone model tools
outside the service process rely on the pinned backend's single-slot setting.
No new GPU model is loaded. Continuous audio, STT/TTS, streaming VLM,
multi-agent collaboration, workflow persistence, and UI redesign remain outside
Phase 2.1.2.

See the [Phase 2.1.2 engineering report](phase-2.1.2-report.md) for current
measured results and reproducible commands, and the
[Phase 2.1.1 report](phase-2.1.1-report.md) for historical evidence.
