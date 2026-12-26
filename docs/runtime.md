# SkyNet Phase 2.1 Asynchronous Runtime

This document describes the **implemented** Phase 2.1 runtime under
`agent/skynet_agent/runtime/` and its integration into `AgentService`,
`AgentSession`, and `VisualLoop`. Design rationale and rejected alternatives are
recorded in [docs/adr/0007-async-runtime.md](adr/0007-async-runtime.md).

## 1. Architecture

```mermaid
flowchart LR
    CLI["skynet CLI / IPC clients"] -->|"Unix socket (SO_PEERCRED)"| SVC["AgentService (bounded client threads)"]
    SVC -->|"agent.stop (P0 bypass)"| P0["Emergency Stop Fence + daemon control/stop sockets"]
    SVC -->|"agent.do / submit / continue / cancel / status"| SUP["AgentSupervisor (asyncio.TaskGroup thread)"]
    SUP --> BUS["EventBus (P0 bypass + P1-P4 bounded deques)"]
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
| `agent/skynet_agent/runtime/supervisor.py` | `AgentSupervisor`: `asyncio.TaskGroup` owning event dispatcher, task scheduler, lag monitor, optional idle heartbeat, single execution worker, bounded startup/shutdown |
| `agent/skynet_agent/service.py` | Keeps `JsonlConnection` + `SO_PEERCRED` + `SCM_RIGHTS` and existing ops; wires `AgentSupervisor` for `start()`/`stop_serving()` with inline fallback when `start()` is not called |
| `agent/skynet_agent/session.py` / `loop.py` / `decide.py` | Optional `cancel_event`, `execution_guard`, and `register_model_cancel` hooks for task-level cancel without pausing the whole session |

No Rust daemon code (`crates/skynetd`) was replaced or weakened. `skynetd`
remains the sole authoritative execution-policy gate, confirmation broker,
compositor serializer (`ServerState.executing`), and independent stop receiver
(`control.sock`, `skynet-stop.sock`).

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
- Single-process in-memory broadcast to registered subscribers (`Subscription.unsubscribe()` is idempotent).
- FIFO ordering within each priority lane; no global cross-lane ordering or exactly-once delivery claim.
- Anti-starvation slice quotas drain up to `8` `P1`, `4` `P2`, `4` `P3`, and `2` `P4` events per slice before yielding (`asyncio.sleep(0)`). When idle, the dispatcher sleeps on an `asyncio.Event` (zero busy polling).
- Non-critical subscriber exceptions are isolated and counted (`subscriber_errors`). Critical subscriber failures invoke `emergency_stop`.
- Observational events are **never** authoritative task state.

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

`DesktopOwnership` issues a monotonic, non-reusable `(task_id, generation)`
lease acquired by the single-worker executor (`ThreadPoolExecutor(max_workers=1)`)
and checked immediately before every `daemon.propose()` call. Ownership is
released in `finally:` and revoked generations can never re-acquire. This
prevents conflicting agent tasks from mutating the desktop; it does **not**
claim exclusive control over the physical user's input.

## 4. Cancellation and emergency stop

```mermaid
sequenceDiagram
    participant C as Client
    participant S as AgentService / Supervisor
    participant R as TaskRegistry / Token
    participant W as Worker (Session/VisualLoop)
    participant D as skynetd

    C->>S: agent.cancel(task_id)
    S->>R: request_cancel(task_id)
    R-->>S: CancelAck(state=cancelling, ack_ms, in_flight_at_cancel)
    R->>W: token.cancel() -> call_soon_threadsafe(cancel.set)
    S-->>C: immediate acknowledgement
    W->>W: abort waits / block next daemon.propose via execution_guard
    W-->>S: unwind & release DesktopOwnership
    S->>R: finish(cancelled | already_completed)
    Note over C,D: agent.stop bypasses P1-P4 queues, sets _stopped_flag, calls preempt(), emergency_stop(), and signals control.sock + skynet-stop.sock
```

- **Stages distinguished:** request (`cancel_requested_ns`), acknowledgement (`cancel_acknowledged_ns`), quiescence (`quiesced_ns`), and completion (`completed_ns`).
- **Task-level cancel (`agent.cancel`)** aborts one task and leaves `AgentSession` in `idle` (no suspended checkpoint retained) so subsequent tasks can proceed.
- **Session emergency stop (`agent.stop`)** bypasses ordinary queues, trips `_stopped_flag` and `session.preempt()`, cancels all queued/active tasks, wakes registered model `asyncio.Event`s immediately, and notifies both daemon `control.sock` and `skynet-stop.sock`.
- **In-flight honesty:** If `daemon.propose` was already dispatched before cancellation arrived, `in_flight_at_cancel` is `true` and committed external side effects are never falsely claimed as rolled back. If native `llama.cpp` inference cannot stop instantaneously, its late result cannot pass `execution_guard` to trigger new desktop actions.

## 5. IPC operations (`agent.sock`)

Existing operations (`agent.do`, `agent.propose`, `agent.stop`, `agent.resume`,
`agent.continue`, `agent.status`) retain their contracts. `agent.status` adds
a sanitized `runtime` field. New Phase 2.1 thin IPC operations:

| Op | Payload | Behavior |
|---|---|---|
| `agent.submit` | Same as `agent.do` | Non-blocking enqueue; returns `{task_id, correlation_id, generation, state: "queued"}` or `service_busy` when full |
| `agent.cancel` | `{"task_id": str, "reason"?: str}` | Immediate idempotent cancel acknowledgement |
| `agent.task_status` | `{"task_id": str}` | Sanitized task snapshot (no instruction/screen/secrets) |
| `agent.tasks` | `{"limit"?: 1..256}` | Bounded recent task list + registry counts |
| `agent.runtime_status` | `{}` | Queue depths, saturation, loop lag, ownership, metrics, shutdown state |

Thin CLI wrappers expose these operations directly:

- `skynet do --async "<instruction>"` (calls `agent.submit`)
- `skynet cancel <task_id> [--reason <str>]` (calls `agent.cancel`)
- `skynet tasks [--limit 1..256]` (calls `agent.tasks`)
- `skynet task-status <task_id>` (calls `agent.task_status`)

## 6. Startup, shutdown, and failure handling

- **Startup:** `AgentService.start()` applies process hardening, starts `AgentSupervisor` (waiting until `asyncio.TaskGroup` tasks — `event-dispatcher`, `task-scheduler`, `lag-monitor`, and `idle-heartbeat` — are ready), then binds `agent.sock` and emits `READY=1`.
- **Failure isolation:** Unexpected task exceptions resolve as `FAILED`, release `DesktopOwnership`, and leave the supervisor healthy for subsequent queued tasks. Idle heartbeat errors emit `SERVICE_FAILED` without killing unrelated tasks (while preserving fail-closed lease stop behavior in `_idle_heartbeat`).
- **Shutdown:** `AgentSupervisor.shutdown(timeout=...)` is idempotent and bounded: stops accepting new ordinary work, emits `SHUTDOWN_REQUESTED` (`P0`), cancels all queued/active tasks, joins the loop thread within deadline, cancels lingering asyncio tasks if overdue, shuts down the executor (`wait=clean`), and returns `{clean, unresolved_tasks, shutdown_ms}`.

## 7. Benchmark evidence (synthetic in-process)

Captured with `PYTHONPATH=agent uv run --frozen python scripts/bench-runtime --tasks 50 --burst-events 200 --soak-seconds 2.0`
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

**Live `llama-server` cancellation check** (`PYTHONPATH=agent uv run --frozen python scripts/test-live-model-cancel --socket "$XDG_RUNTIME_DIR/skynet/llama.sock" --cancel-after 0.15`, pinned `GUI-Owl-1.5-4B-Instruct` on RTX 3050): `cancel_ack_ms: 0.21`, `abort_return_ms: 2.546`, `model_decision_cancelled: true`, `guard_blocked_after_cancel: true`, `healthy_after_cancel: true` (`health_recovery_ms: 6.436`), `followup_ok: true` (`followup_ms: 1994.296`), `shutdown_clean: true`.

## 8. Limitations and extension points

- Desktop mutation execution remains intentionally single-worker (`max_workers=1`).
- `SocketDaemonPeer` still uses one blocking socket lock because `skynetd`'s `handle_connection` (`crates/skynetd/src/server.rs:4359-4425`) processes one frame sequentially per `UnixStream`. Client-side multiplexing alone would still head-of-line block inside `skynetd`; true concurrent `context.get`/`session.status` requires a Rust-side `skynetd` dispatch change. Heartbeat only runs while idle.
- Native C++ `llama.cpp` inference may continue using GPU cycles until HTTP disconnect/return, though late results are blocked by `execution_guard`.
- Continuous audio/STT/TTS, streaming VLM, multi-agent collaboration, persistent workflows, GPU scheduling, and UI redesign are out of scope for Phase 2.1. Future sources plug into `EventBus.publish()` and `AgentSupervisor.submit()` without changing `skynetd`'s authority.
