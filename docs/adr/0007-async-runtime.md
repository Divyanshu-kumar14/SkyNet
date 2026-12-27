# ADR-0007: In-Process Asyncio Runtime and Agent Supervisor (Phase 2.1)

- **Status:** Accepted, amended by Phase 2.1.1
- **Date:** 2026-12-27
- **Base commit:** `7356acf` (`main`, Python `3.14.7`, Rust `1.100.1`, Hyprland `0.57.2`)

## Context

SkyNet's Python agent service (`agent/skynet_agent/service.py`) currently runs as a
thread-per-connection Unix-socket server where `agent.do` and `agent.continue`
block on a single `threading.Lock` (`_do_lock`) for the entire lifetime of an
instruction (including model inference, daemon RPCs, and verification polling).
Specifically, Stage 1 discovery found:

1. **No typed internal event bus or task registry.** `protocol.py` models wire
   events *from* `skynetd`, `audit.py` stores fsync'd journal records, and
   `eval/metrics.py` holds an unbounded, non-thread-safe `SpanRecorder`.
2. **Blocking execution boundaries.**
   - `AgentService._handle_do` / `_handle_continue` serialize on `_do_lock`.
   - `AgentService._handle_propose` spawns a fresh `asyncio.run(...)` per call.
   - `VisualLoop._model_plan` calls `_run_awaitable(...)` (new `asyncio.run` or
     daemon thread + `join`), and `await_model_plan_cancellable` polls
     `stop_event` with `await asyncio.sleep(0.01)`.
   - `SocketDaemonPeer` serializes all `daemon.sock` RPCs on a single blocking
     socket lock (`_lock`).
   - `AgentService._workers` are joined with a 1 s timeout in `stop_serving()`.
3. **Session-wide stop only.** `AgentSession` exposes one `threading.Event`
   (`_stop_event`) with no per-task cancellation token or generation lease.
   Cancelling one task forces pausing the whole session.
4. **Existing strong boundaries worth reusing.**
   - `crates/skynetd` already owns independent `skynet-stop.sock` and
     `control.sock`, `ServiceExecutor::cancel_all()`, `ServerState.executing`
     action serialization, execution-time policy enforcement, `SessionGuard`,
     and `DaemonJournal`.
   - `agent/skynet_agent/transport.py` already implements `SO_PEERCRED` and
     bounded `SCM_RIGHTS` JSONL framing.
   - Baseline targeted suite (`test_service.py`, `test_session.py`,
     `test_loop.py`, `test_cli.py`): **`222 passed in 44.43s`**.

Target hardware (i5-13450HX, RTX 3050 6 GB, 16 GB DDR5) rules out external
message brokers and duplicate model instances.

## Decision

Introduce a minimal in-process runtime package under `agent/skynet_agent/runtime/`
and integrate `AgentService`, `AgentSession`, and `VisualLoop` into it without
rewriting `skynetd` or replacing `VisualLoop`:

1. **`events.py` — Typed immutable event system + priority scheduling:**
   - Frozen slotted dataclass `RuntimeEvent` with `event_id`, `event_type`,
     `schema_version=1`, `monotonic_ns`, `wall_time_ns`, `source`, `priority`,
     `correlation_id`, `task_id`, `causation_id`, and typed frozen payloads
     (no raw screenshots, audio, credentials, full prompts, or unrestricted dicts).
   - Independent P0 bypass (`EMERGENCY_STOP`, `SHUTDOWN`) invoked directly on
     the caller thread without entering any queued lane.
   - Separate bounded `asyncio.Queue` lanes for P1 (`CANCEL`/`INTERRUPT`), P2
     (`USER_REQUEST`/`USER_MESSAGE`/`TASK_CONTROL`), P3 (`TASK_LIFECYCLE`/
     `EXECUTION`/`SYSTEM`), and P4 (`TELEMETRY`/`OBSERVATION_HINT`).
   - Weighted anti-starvation draining (all P1, up to 4 P2, up to 4 P3, up to 2 P4
     per round, yielding with `asyncio.sleep(0)` when busy, sleeping on a single
     `asyncio.Event` when idle — zero busy polling).
   - Explicit fail-fast `EventQueueFullError` on P1–P3 overflow (never silent
     drops). Lossy drop-oldest / latest-state coalescing on P4 only.
   - Delivery semantics: in-process single-process broadcast; FIFO within a
     priority lane (not globally ordered across lanes); observational events are
     never authoritative task state.

2. **`tasks.py` — Authoritative `TaskRegistry` + `DesktopOwnership`:**
   - Single-lock state machine: `CREATED`, `QUEUED`, `RUNNING`, `CANCELLING`,
     `CANCELLED`, `COMPLETED`, `FAILED`. Terminal states are immutable.
   - Duplicate cancellation is idempotent. Bounded retention (`max_retained_tasks=256`)
     evicts oldest terminal records first and never drops active/queued tasks.
   - `CancellationToken` combines a `threading.Event` with registered
     `(loop, asyncio.Event)` hooks so cancellation wakes async model calls via
     `call_soon_threadsafe` immediately instead of polling every 10 ms.
   - `DesktopOwnership` tracks a monotonic, non-reusable `(task_id, generation)`
     lease checked immediately before every `daemon.propose` call alongside
     `skynetd`'s authoritative `ServerState.executing` lock and policy gate.
     Does not claim exclusive control over the physical user's input.

3. **`observability.py` — Bounded runtime metrics:**
   - Reuses `skynet_agent.eval.metrics.percentile_summary` over fixed-size
     `collections.deque` sample windows for event enqueue/dispatch, control ack,
     cancel ack/completion, queue wait, task execution, and event-loop lag.
   - Tracks queue depth, saturation/drop/coalesce counts, service failures,
     ownership contention, active/queued counts, and shutdown duration.
   - Emits sanitized snapshots containing no instructions, frames, or secrets.

4. **`supervisor.py` — Structured `AgentSupervisor`:**
   - Dedicated `asyncio` event-loop thread managed by `asyncio.TaskGroup`.
   - Owns event dispatch, bounded task queue (`max_queued_tasks=16`), single
     bounded execution worker (`ThreadPoolExecutor(max_workers=1)`), supervised
     idle heartbeat task, and optional periodic event-loop lag probe.
   - Decouples task submission/control from desktop execution so `agent.status`,
     `agent.runtime_status`, `agent.cancel`, `agent.stop`, and `agent.submit`
     remain responsive while a task blocks in inference or daemon IPC.
   - Preserves `AgentService.dispatch(...)` inline mode when `start()` has not
     been called (avoiding leaked background threads in unit tests that never
     call `stop_serving()`), while routing both paths through the exact same
     `TaskRegistry`, `DesktopOwnership`, `CancellationToken`, and `EventBus`.
   - Bounded graceful shutdown: rejects new ordinary work, cancels queued/active
     tasks, stops supervised tasks, waits within deadline, and reports any
     unresolved worker honestly without blocking indefinitely.

5. **Minimal integration seams:**
   - `AgentService` keeps `JsonlConnection` + `SO_PEERCRED` + `SCM_RIGHTS`,
     all existing IPC ops (`agent.do`, `agent.propose`, `agent.stop`,
     `agent.resume`, `agent.continue`, `agent.status`), and existing CLI
     compatibility (`_handle_do` hook kept for `test_cli.py`). Adds opt-in thin
     ops: `agent.submit`, `agent.cancel`, `agent.task_status`, `agent.tasks`,
     `agent.runtime_status`.
   - `AgentSession.run_instruction` and `VisualLoop` accept optional
     `cancel_event`, `execution_guard`, and `register_model_cancel` hooks so
     task cancellation aborts without pausing the entire session, while
     emergency stop keeps existing `paused` semantics and independent
     `control.sock` / `skynet-stop.sock` forwarding.

## Rejected Alternatives

- **External broker (Redis/Kafka/RabbitMQ/Celery):** disproportionate memory,
  latency, ops, and attack-surface cost on a single-user 6 GB VRAM laptop.
- **Rewriting `JsonlConnection` on `asyncio.start_unix_server`:** requires
  reimplementing `MSG_PEEK` + `SCM_RIGHTS` descriptor lifecycle and breaks
  existing synchronous test harnesses (`test_cli.py`).
- **Pure priority queue for emergency stop:** violates safety isolation because
  a saturated scheduler or stalled handler could delay stop delivery.
- **Replacing `VisualLoop` with a brand-new async loop:** high regression risk
  against 831 existing tests and violates evolution-not-replacement.
- **Multiple concurrent desktop workers:** unsafe and ungrounded on a single
  Wayland seat; `skynetd` serializes desktop execution anyway.

## Consequences

- **Positive:** Immediate control responsiveness during slow inference; true
  per-task cancellation with generation-checked mutation guards; zero-poll
  event-driven cancel wakeup; bounded queues/retention/metrics; clean
  foundation for future continuous input or background tasks without touching
  `skynetd`'s authority.
- **Negative / Limitations:** Desktop execution remains intentionally single-worker
  (queued tasks wait for desktop ownership); `SocketDaemonPeer` still uses one
  blocking socket lock (heartbeat only runs while idle); native C++ `llama.cpp`
  inference may continue consuming GPU cycles until its HTTP connection closes
  or returns, though its late result cannot trigger new desktop mutations.
- **Security invariant preserved:** `skynetd` remains the sole authoritative
  policy gate and action serializer; `AgentSupervisor` can only narrow/cancel
  execution, never bypass policy or confirmation.

## Phase 2.1.1 amendment

Queue admission, dequeue, cancellation and shutdown serialize under one
supervisor state lock. Registry transitions and token cancellation follow the
state → registry → token lock order. Handle resolution and event callbacks run
outside these locks. Queued cancellation removes pending items immediately;
unresolved workers prevent runtime restart. The event dispatcher has its own
owned thread so observer stalls cannot block scheduler or heartbeat progress.
P1–P3 publication failure is visible through saturation counters and consumers
reconcile against authoritative state; IPC and handles carry required replies.

For daemon concurrency, we chose the hybrid of a serialized owner connection
and independent authenticated control connections. The supervised service opts
into daemon task-generation validation, with a lease-authenticated cancellation
floor and existing guarded execution/confirmation revocation. Health is a cheap
lease-authenticated snapshot that runs during execution without renewing the
watchdog. Context and capture retain owner-stream consistency and descriptor
association. Full request multiplexing would require response/descriptor
correlation, new ordering rules and more execution-policy concurrency, without a
demonstrated need for this phase. Existing emergency stop remains independent.

This amendment supersedes the earlier same-loop dispatcher and idle-only
heartbeat design. See [runtime contracts](../runtime.md) and the
[engineering report](../phase-2.1.1-report.md) for measured evidence and limits.

## Phase 2.1.2 amendment

The service now uses a separate bounded authenticated control listener, a
monotonic stop epoch with acknowledgement gating, and one shared bounded local
model admission controller. Cancelled waiting requests release their slot;
active backend exchanges retain their slot until response completion. Unknown
transport termination fences further model requests. The independent Rust
generation and emergency-stop fences remain authoritative.

Task snapshots and lifecycle notifications include per-task revisions. Loss is
recoverable through bounded registry snapshots and explicit gap counters.
Noncritical observers receive bounded isolated mailboxes with disconnect on
overflow; trusted critical and P0 handlers retain fail-closed semantics. See
[the runtime contract](../runtime.md) and
[Phase 2.1.2 qualification](../phase-2.1.2-report.md).

## Related Decisions

- [ADR-0001.md](../../ADR-0001.md) — Core process architecture
- [0005-model.md](0005-model.md) — Local VLM serving and isolation
- [0006-cloud-consent.md](0006-cloud-consent.md) — Cloud consent boundary
