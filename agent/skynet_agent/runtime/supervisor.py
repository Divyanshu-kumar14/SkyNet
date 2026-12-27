"""Structured asyncio AgentSupervisor coordinating tasks, events, ownership, and shutdown."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

from skynet_agent.runtime.background import BackgroundRequest, run_background
from skynet_agent.runtime.events import (
    ControlRequestPayload,
    EventBus,
    EventPriority,
    EventQueueFullError,
    EventType,
    ServiceEventPayload,
    SystemStopPayload,
    TaskLifecyclePayload,
    TaskProgressPayload,
    UserRequestPayload,
    make_event,
)
from skynet_agent.runtime.observability import RuntimeMetrics
from skynet_agent.runtime.plans import MAX_REVISIONS, PlanStep, TaskPlan
from skynet_agent.runtime.tasks import (
    MAX_TASK_RESULT_BYTES,
    TERMINAL_TASK_STATES,
    CancelAck,
    CancellationToken,
    DesktopLease,
    DesktopOwnership,
    ExecutionClass,
    TaskQueueFullError,
    TaskRegistry,
    TaskState,
)

_WORKER_LIMITS = {
    ExecutionClass.DESKTOP_MUTATION: 1,
    ExecutionClass.BACKGROUND_READ_ONLY: 2,
    ExecutionClass.MODEL_INFERENCE: 1,
}
_MAX_HIGH_PRIORITY_BURST = 3


@dataclass(frozen=True, slots=True)
class TaskExecutionContext:
    """Execution handle handed to a supervised task callable."""

    task_id: str
    correlation_id: str
    generation: int
    token: CancellationToken
    is_execution_allowed: Callable[[], bool]
    register_model_cancel: Callable[[asyncio.AbstractEventLoop, asyncio.Event], Callable[[], None]]
    report_phase: Callable[[str], None]
    wait_for_fence: Callable[[], None] = lambda: None

    @property
    def cancel_event(self) -> threading.Event:
        return self.token.thread_event


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Normalized execution result returned by a task callable."""

    value: Any
    ok: bool
    error_code: str | None = None
    cancelled: bool = False
    executed_actions: int = 0
    model_calls: int = 0
    route_kind: str | None = None
    effects_reconciled: bool = False


TaskRunner = Callable[[TaskExecutionContext], TaskOutcome]


class SubmittedTask:
    """Handle returned immediately by ``AgentSupervisor.submit()``."""

    __slots__ = ("task_id", "correlation_id", "generation", "_done", "_lock", "_outcome", "_notify")

    def __init__(self, task_id: str, correlation_id: str, generation: int) -> None:
        self.task_id = task_id
        self.correlation_id = correlation_id
        self.generation = generation
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._outcome: TaskOutcome | None = None
        self._notify: Callable[[str], None] | None = None

    def on_success(self, notify: Callable[[str], None]) -> None:
        """Register a nonblocking observer, including for already-finished work."""
        with self._lock:
            outcome = self._outcome
            if outcome is None:
                self._notify = notify
                return
        if outcome.ok:
            notify(self.task_id)

    def _resolve(self, outcome: TaskOutcome) -> None:
        with self._lock:
            if self._outcome is not None:
                return
            self._outcome = outcome
            self._done.set()
            notify, self._notify = self._notify, None
        if notify is not None and outcome.ok:
            notify(self.task_id)

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def outcome(self) -> TaskOutcome | None:
        with self._lock:
            return self._outcome

    def wait(self, timeout: float | None = None) -> TaskOutcome | None:
        if not self._done.wait(timeout=timeout):
            return None
        return self.outcome()


@dataclass(slots=True)
class _QueuedItem:
    task_id: str
    correlation_id: str
    generation: int
    token: CancellationToken
    runner: TaskRunner
    handle: SubmittedTask
    on_phase: Callable[[str], None] | None
    execution_class: ExecutionClass
    high_priority: bool
    plan: TaskPlan | None = None
    attempt_revision: int = 1
    replan_fencing: bool = False
    plan_runner: Callable[[TaskExecutionContext, TaskPlan, PlanStep], TaskOutcome] | None = None
    paused_at: float | None = None

    @property
    def ready(self) -> bool:
        return self.paused_at is None and (self.plan is None or self.plan.pending is None)


class AgentSupervisor:
    """Single in-process asyncio supervisor for SkyNet's Python runtime.

    Owns:
    - ``EventBus`` (with independent P0 safety bypass)
    - ``TaskRegistry`` (authoritative state machine with bounded retention)
    - ``DesktopOwnership`` (monotonic generation lease complementing ``skynetd``)
    - ``RuntimeMetrics`` (bounded latency/saturation windows)
    - A dedicated ``asyncio`` loop thread running ``asyncio.TaskGroup``
    - Bounded, independently admitted desktop, background and model work.
    """

    def __init__(
        self,
        *,
        max_queued_tasks: int = 16,
        max_retained_tasks: int = 256,
        heartbeat_interval_s: float = 5.0,
        lag_probe_interval_s: float = 0.25,
        shutdown_timeout_s: float = 3.0,
        on_emergency_stop: Callable[[str], None] | None = None,
        on_active_cancel: Callable[[int, float], bool | None] | None = None,
        idle_heartbeat: Callable[[], None] | None = None,
        can_run_heartbeat: Callable[[], bool] | None = None,
    ) -> None:
        if type(max_queued_tasks) is not int or max_queued_tasks <= 0:
            raise ValueError("max_queued_tasks must be a positive int")
        if shutdown_timeout_s <= 0:
            raise ValueError("shutdown_timeout_s must be positive")

        self.metrics = RuntimeMetrics()
        self.bus = EventBus(
            on_critical_failure=self._handle_critical_event_failure,
            on_enqueue=lambda _prio, ms: self.metrics.record_enqueue(ms),
            on_dispatch=lambda _prio, ms: self.metrics.record_dispatch(ms),
        )
        self._queue_limits = {
            ExecutionClass.DESKTOP_MUTATION: max_queued_tasks,
            ExecutionClass.BACKGROUND_READ_ONLY: max_queued_tasks,
            ExecutionClass.MODEL_INFERENCE: min(max_queued_tasks, 4),
        }
        self.registry = TaskRegistry(
            max_retained_tasks=max_retained_tasks,
            max_non_terminal_tasks=sum(self._queue_limits.values()) + sum(_WORKER_LIMITS.values()),
        )
        self.ownership = DesktopOwnership()

        self._heartbeat_interval_s = max(0.05, float(heartbeat_interval_s))
        self._lag_probe_interval_s = max(0.02, float(lag_probe_interval_s))
        self._shutdown_timeout_s = float(shutdown_timeout_s)
        self._on_emergency_stop = on_emergency_stop
        self._on_active_cancel = on_active_cancel
        self._idle_heartbeat = idle_heartbeat
        self._can_run_heartbeat = can_run_heartbeat

        self._state_lock = threading.Lock()
        self._last_desktop_generation = 0
        self._workers_changed = threading.Condition(self._state_lock)
        self._lifecycle_lock = threading.Lock()
        self._pending: list[_QueuedItem] = []
        self._active: dict[str, _QueuedItem] = {}
        self._high_streak = dict.fromkeys(_WORKER_LIMITS, 0)
        self._wake_pending = False
        self._executor: ThreadPoolExecutor | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async: asyncio.Event | None = None
        self._sched_wake: asyncio.Event | None = None
        self._ready = threading.Event()
        self._running = False
        self._shutting_down = False
        self._stopped = False
        self._stop_in_progress = False
        self._failed = False
        self._dispatcher: threading.Thread | None = None
        self._dispatch_loop: asyncio.AbstractEventLoop | None = None
        self._dispatch_stop: asyncio.Event | None = None
        self._start_error: BaseException | None = None
        self._unresolved_workers: list[str] = []
        self._safety_unregister = self.bus.register_safety_handler(self._handle_p0_event)
        self._last_shutdown_report: dict[str, Any] | None = None

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._running and not self._shutting_down and not self._failed

    def _handle_critical_event_failure(self, event_name: str, _exc: BaseException) -> None:
        self.metrics.record_service_failure()
        if event_name == EventType.EMERGENCY_STOP_REQUESTED.value:
            with self._state_lock:
                self._failed = True
                self._shutting_down = True
            self._wake_stop()
            self._stop_dispatcher()
            return
        self._fail_runtime("critical_subscriber_failure")

    def _handle_p0_event(self, event: Any) -> None:
        if event.event_type is EventType.EMERGENCY_STOP_REQUESTED:
            if self._on_emergency_stop is not None:
                self._on_emergency_stop(event.payload.source)

    def _publish_notification(
        self,
        event_type: EventType,
        *,
        correlation_id: str,
        payload: Any,
        source: str = "supervisor",
        task_id: str | None = None,
        priority: EventPriority | None = None,
    ) -> None:
        # Notifications are recoverable via registry/handle snapshots. The bus
        # counts every saturated lane; control operations never depend on delivery.
        event = make_event(
            event_type,
            source=source,
            correlation_id=correlation_id,
            payload=payload,
            task_id=task_id,
            priority=priority,
        )
        try:
            self.bus.publish(event)
        except EventQueueFullError:
            pass

    def start(self, *, timeout: float = 5.0) -> None:
        """Start the supervisor and reject restart until earlier workers are joined."""
        with self._lifecycle_lock:
            with self._state_lock:
                if self._running and not self._shutting_down and not self._failed:
                    return
                if self._thread is not None or self._dispatcher is not None:
                    raise RuntimeError("previous supervisor shutdown has not completed")
                self._shutting_down = False
                self._failed = False
                self._stopped = False
                self._start_error = None
                self._unresolved_workers = []
                self._ready.clear()
                self._executor = ThreadPoolExecutor(
                    max_workers=sum(_WORKER_LIMITS.values()), thread_name_prefix="skynet-exec"
                )
                self._high_streak = dict.fromkeys(_WORKER_LIMITS, 0)
                self._wake_pending = False
                self._dispatcher = threading.Thread(
                    target=self._run_dispatcher, name="skynet-events", daemon=True
                )
                self._thread = threading.Thread(
                    target=self._run_thread, name="skynet-supervisor", daemon=True
                )
                try:
                    self._dispatcher.start()
                    self._thread.start()
                except BaseException as exc:
                    self._start_error = exc
                    self._failed = True
                    self._shutting_down = True
                    if self._dispatcher.ident is None:
                        self._dispatcher = None
                    if self._thread.ident is None:
                        self._thread = None
                    self._ready.set()
            ready = self._ready.wait(timeout=timeout)
            if not ready or self._start_error is not None or not self.is_running:
                self._shutdown_locked(timeout=min(1.0, self._shutdown_timeout_s))
                raise RuntimeError("supervisor startup failed") from self._start_error

    def _fail_runtime(self, reason: str) -> None:
        with self._state_lock:
            self._failed = True
            self._shutting_down = True
        self.emergency_stop(source=reason)
        self._wake_stop()
        self._stop_dispatcher()

    def _run_dispatcher(self) -> None:
        async def dispatch() -> None:
            stop = asyncio.Event()
            with self._state_lock:
                self._dispatch_loop = asyncio.get_running_loop()
                self._dispatch_stop = stop
                if self._shutting_down:
                    stop.set()
            await self.bus.dispatch_loop(stop)
            if not stop.is_set():
                raise RuntimeError("event dispatcher exited unexpectedly")

        try:
            asyncio.run(dispatch())
        except BaseException:
            self.metrics.record_service_failure()
            self._fail_runtime("event_dispatcher_failed")
        finally:
            with self._state_lock:
                self._dispatch_loop = None
                self._dispatch_stop = None

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._async_main())
        except BaseException as exc:
            with self._state_lock:
                if not self._ready.is_set():
                    self._start_error = exc
                    self._ready.set()
            self.metrics.record_service_failure()
            self._fail_runtime("supervisor_failed")
        finally:
            with self._state_lock:
                self._running = False
                self._loop = None
                self._stop_async = None
                self._sched_wake = None

    async def _async_main(self) -> None:
        loop = asyncio.get_running_loop()
        stop_async = asyncio.Event()
        sched_wake = asyncio.Event()
        with self._state_lock:
            self._loop = loop
            self._stop_async = stop_async
            self._sched_wake = sched_wake
            self._running = not self._shutting_down
            if self._shutting_down:
                stop_async.set()
            self._ready.set()
        self._publish_notification(
            EventType.SERVICE_STARTED,
            correlation_id="supervisor",
            payload=ServiceEventPayload(service_name="supervisor"),
        )

        async def supervise(coro: Any) -> None:
            await coro
            with self._state_lock:
                stopping = self._shutting_down
            if not stopping and not stop_async.is_set():
                raise RuntimeError("supervised service exited unexpectedly")

        async with asyncio.TaskGroup() as tg:
            tg.create_task(
                supervise(self._scheduler_loop(stop_async, sched_wake)), name="task-scheduler"
            )
            tg.create_task(supervise(self._lag_monitor_loop(stop_async)), name="lag-monitor")
            if self._idle_heartbeat is not None:
                tg.create_task(supervise(self._heartbeat_loop(stop_async)), name="idle-heartbeat")

    def _wake_scheduler(self) -> None:
        with self._state_lock:
            loop = self._loop
            wake = self._sched_wake
            if loop is None or wake is None or self._wake_pending:
                return
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                return
            self._wake_pending = True

    def _wake_stop(self) -> None:
        with self._state_lock:
            loop = self._loop
            stop_async = self._stop_async
            wake = self._sched_wake
        if loop is None:
            return
        for ev in (stop_async, wake):
            if ev is not None:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass

    def _stop_dispatcher(self) -> None:
        with self._state_lock:
            loop, stop = self._dispatch_loop, self._dispatch_stop
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass

    def _cancel_all_locked(
        self, reason: str
    ) -> tuple[list[tuple[CancelAck, dict[str, Any]]], list[_QueuedItem]]:
        # State -> registry -> token. No event callbacks or handle resolution here.
        acks = self.registry.cancel_all(reason=reason)
        queued = list(self._pending)
        self._pending.clear()
        return acks, queued

    @staticmethod
    def _resolve_cancelled(items: list[_QueuedItem], reason: str) -> None:
        for item in items:
            item.handle._resolve(TaskOutcome(None, False, item.token.reason or reason, True))

    def _publish_bulk_cancelled(
        self, acks: list[tuple[CancelAck, dict[str, Any]]], items: list[_QueuedItem]
    ) -> None:
        by_id = {item.task_id: item for item in items}
        for ack, snap in acks:
            if ack.newly_requested:
                self._publish_notification(
                    EventType.TASK_CANCELLATION_REQUESTED,
                    correlation_id=str(snap["correlation_id"]),
                    source="control",
                    task_id=ack.task_id,
                    payload=ControlRequestPayload(
                        ack.task_id, str(snap["cancel_reason"]), int(snap["revision"])
                    ),
                )
                if ack.task_id in by_id:
                    self._publish_terminal(by_id[ack.task_id], snap)

    def submit(
        self,
        runner: TaskRunner,
        *,
        source: str = "ipc",
        correlation_id: str | None = None,
        instruction_chars: int = 0,
        has_expects: bool = False,
        max_steps: int = 12,
        max_seconds: int = 300,
        on_phase: Callable[[str], None] | None = None,
    ) -> SubmittedTask:
        """Queue a trusted desktop runner in monotonically increasing fence order."""
        return self._submit(
            runner,
            execution_class=ExecutionClass.DESKTOP_MUTATION,
            source=source,
            correlation_id=correlation_id,
            instruction_chars=instruction_chars,
            has_expects=has_expects,
            max_steps=max_steps,
            max_seconds=max_seconds,
            on_phase=on_phase,
        )

    def submit_plan(
        self,
        plan: TaskPlan,
        runner: Callable[[TaskExecutionContext, TaskPlan, PlanStep], TaskOutcome],
        *,
        correlation_id: str,
        execution_class: ExecutionClass = ExecutionClass.DESKTOP_MUTATION,
        on_phase: Callable[[str], None] | None = None,
    ) -> SubmittedTask:
        return self._submit(
            lambda ctx: runner(ctx, plan, plan.remaining[0]),
            execution_class=execution_class,
            correlation_id=correlation_id,
            instruction_chars=len(plan.objective),
            plan=plan,
            plan_runner=runner,
            on_phase=on_phase,
        )

    def inspect_plan(
        self, task_id: str | None = None, *, repeat: bool = False
    ) -> dict[str, Any] | None:
        with self._state_lock:
            if task_id is None:
                desktop = self.registry.desktop_snapshot(desktop_only=True)
                live = [record for record in desktop if record["state"] not in TERMINAL_TASK_STATES]
                if len(live) > 1:
                    raise ValueError("Multiple desktop tasks are active. Specify a task ID.")
                if repeat:
                    if live:
                        raise ValueError("A desktop task is still active. Specify what to repeat.")
                    if not desktop or desktop[0]["state"] != TaskState.COMPLETED:
                        raise ValueError("No recent completed desktop task to repeat.")
                    task_id = desktop[0]["task_id"]
                elif live and live[0]["state"] in {
                    TaskState.QUEUED,
                    TaskState.RUNNING,
                    TaskState.PAUSED,
                }:
                    task_id = live[0]["task_id"]
                else:
                    raise ValueError("No available active desktop task. Specify a task ID.")
            else:
                task_id = self.registry.resolve_task_id(task_id)
            plan = self.registry.get_plan(task_id)
            record = self.registry.get(task_id)
            return (
                {
                    **plan.snapshot(task_id),
                    "state": record["state"],
                    "priority": record["priority"],
                    "generation": record["generation"],
                }
                if plan and record
                else None
            )

    def set_task_paused(self, task_id: str, *, paused: bool) -> dict[str, Any]:
        with self._state_lock:
            item = self._active.get(task_id) or next(
                (entry for entry in self._pending if entry.task_id == task_id), None
            )
            record = self.registry.get(task_id)
            if (
                self._stopped
                or self._shutting_down
                or item is None
                or item.plan is None
                or item.plan.terminal
                or item.plan.pending is not None
                or item.token.is_cancelled
                or record is None
            ):
                raise ValueError("task is unavailable for pause or resume")
            state = record["state"]
            if paused:
                if state == TaskState.PAUSED or record["pause_requested"]:
                    return {"state": "paused" if state == TaskState.PAUSED else "pausing"}
                if state not in {TaskState.QUEUED, TaskState.RUNNING}:
                    raise ValueError("only queued or running plans can pause")
                if self.registry.request_plan_pause(task_id) is TaskState.RUNNING:
                    return {"state": "pausing"}
                item.paused_at = time.monotonic()
                return {"state": "paused"}
            if state != TaskState.PAUSED or item.paused_at is None:
                raise ValueError("only paused plans can resume")
            if item.plan.completed:
                item.plan.paused_seconds += time.monotonic() - item.paused_at
            item.paused_at = None
            self.registry.mark_queued(task_id)
        self._wake_scheduler()
        return {"state": "queued"}

    def modify_plan(
        self,
        task_id: str | None,
        operation: str,
        value: Any,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        received = time.monotonic_ns()
        with self._state_lock:
            candidates = [*self._pending, *self._active.values()]
            if task_id is None:
                if len(candidates) != 1:
                    raise ValueError("specify a task ID; active task reference is ambiguous")
                task_id = candidates[0].task_id
            item = next((entry for entry in candidates if entry.task_id == task_id), None)
            if item is None or item.plan is None:
                raise ValueError("specify an active planned task")
            plan = item.plan
            record = self.registry.get(task_id)
            if (
                self._stopped
                or self._shutting_down
                or item.token.is_cancelled
                or plan.terminal
                or plan.pending is not None
                or record is None
                or record["pause_requested"]
                or record["state"] not in {"queued", "running", "paused"}
            ):
                raise ValueError("task is unavailable for modification")
            if expected_revision is not None and expected_revision != plan.revision:
                raise ValueError("stale plan revision")
            if operation == "append_steps" and task_id in self._active:
                raise ValueError("pause the task at a checkpoint before appending steps")
            if operation == "priority":
                if value not in ("high", "normal") or plan.revision >= MAX_REVISIONS:
                    raise ValueError("invalid priority or revision limit reached")
                item.high_priority = value == "high"
                self.registry.set_priority(task_id, item.high_priority)
                plan.revision += 1
                elapsed = round((time.monotonic_ns() - received) / 1e6, 3)
                modification = {
                    "revision": plan.revision,
                    "operation": operation,
                    "ack_ms": elapsed,
                    "fence_ms": 0.0,
                    "replan_ms": elapsed,
                    "interrupted_active_step": False,
                    "status": "applied",
                }
                plan.modifications.append(modification)
                return {"task_id": task_id, "plan_revision": plan.revision, **modification}
            if (
                operation == "remove_step"
                and task_id in self._active
                and plan.remaining
                and value == plan.remaining[0].id
            ):
                raise ValueError("running step may have executed; replace remaining steps instead")
            candidate = plan.propose(operation, value)
            obsolete = [step.id for step in plan.remaining if step not in candidate[0]]
            ack_ns = time.monotonic_ns()
            active = task_id in self._active
            interrupt = active and operation != "remove_step"
            if active:
                plan.pending = candidate
                item.replan_fencing = True
                if interrupt:
                    item.token.cancel("plan_superseded")
                    self.registry.update_phase(task_id, "replanning")
            else:
                plan.pending = candidate
            confirmed: bool | None = True
            # Keep the admission lock available for stop and cancel during daemon RPC.
            if interrupt and item.execution_class is ExecutionClass.DESKTOP_MUTATION:
                confirmed = None
        if interrupt and item.execution_class is ExecutionClass.DESKTOP_MUTATION:
            try:
                confirmed = (
                    self._on_active_cancel(item.generation, 0.5) if self._on_active_cancel else None
                )
            except Exception:
                confirmed = False
        with self._workers_changed:
            if not active:
                record = self.registry.get(task_id)
                if record is None or record["state"] not in {"queued", "paused"} or self._stopped:
                    plan.pending = None
                    self._workers_changed.notify_all()
                    raise ValueError("task cancelled during modification")
                plan.apply(candidate)
            if interrupt and confirmed is not None:
                self.registry.record_action_fence(task_id, confirmed)
            fence_failed = confirmed is False
            fenced_ns = time.monotonic_ns()
            plan.modifications.append(
                {
                    "revision": candidate[2],
                    "operation": operation,
                    "accepted_ms": round((ack_ns - received) / 1e6, 3),
                    "ack_ms": round((fenced_ns - received) / 1e6, 3),
                    "fence_ms": round((fenced_ns - received) / 1e6, 3),
                    "fence_confirmed": confirmed,
                    "interrupted_active_step": interrupt,
                    "superseded_step_ids": obsolete,
                    "status": "aborted" if fence_failed else "pending" if active else "applied",
                    "received_ns": received,
                    "replan_ms": None if active else round((fenced_ns - received) / 1e6, 3),
                }
            )
            if fence_failed:
                plan.pending = None
                self._stopped = True
            item.replan_fencing = False
            self._workers_changed.notify_all()
            response = {
                "task_id": task_id,
                "plan_revision": candidate[2],
                "replanning": active and not fence_failed,
                **plan.modifications[-1],
            }
        if fence_failed:
            self._fail_runtime("task_fence_failed")
            raise RuntimeError("desktop fencing failed")
        self._wake_scheduler()
        return response

    def submit_background(self, payload: dict[str, Any], *, correlation_id: str) -> SubmittedTask:
        request = BackgroundRequest.parse(payload)

        def run(ctx: TaskExecutionContext) -> TaskOutcome:
            ctx.report_phase("inspecting")
            return TaskOutcome(run_background(request, ctx.cancel_event), True)

        return self._submit(
            run,
            execution_class=ExecutionClass.BACKGROUND_READ_ONLY,
            high_priority=request.high_priority,
            correlation_id=correlation_id,
        )

    def submit_model(self, runner: TaskRunner, *, correlation_id: str) -> SubmittedTask:
        """Queue a trusted standalone model caller with no desktop capability."""
        return self._submit(
            runner, execution_class=ExecutionClass.MODEL_INFERENCE, correlation_id=correlation_id
        )

    def _submit(
        self,
        runner: TaskRunner,
        *,
        execution_class: ExecutionClass,
        high_priority: bool = False,
        source: str = "ipc",
        correlation_id: str | None = None,
        instruction_chars: int = 0,
        has_expects: bool = False,
        max_steps: int = 12,
        max_seconds: int = 300,
        on_phase: Callable[[str], None] | None = None,
        plan: TaskPlan | None = None,
        plan_runner: Callable[[TaskExecutionContext, TaskPlan, PlanStep], TaskOutcome]
        | None = None,
    ) -> SubmittedTask:
        """Accept and queue a task without blocking behind active execution."""

        corr = correlation_id or uuid.uuid4().hex
        with self._state_lock:
            if not self._running or self._shutting_down or self._stopped:
                raise RuntimeError("supervisor is not accepting work")
            limit = self._queue_limits[execution_class]
            if sum(item.execution_class == execution_class for item in self._pending) >= limit:
                raise TaskQueueFullError(
                    f"{execution_class.value} queue is full (capacity={limit})"
                )
            record, token = self.registry.create(
                correlation_id=corr,
                source=source,
                execution_class=execution_class,
                high_priority=high_priority,
                plan=plan,
            )
            task_id = record.task_id
            generation = record.generation
            queued_snap = self.registry.mark_queued(task_id)
            handle = SubmittedTask(task_id, corr, generation)
            self._pending.append(
                _QueuedItem(
                    task_id=task_id,
                    correlation_id=corr,
                    generation=generation,
                    token=token,
                    runner=runner,
                    handle=handle,
                    on_phase=on_phase,
                    execution_class=execution_class,
                    high_priority=high_priority,
                    plan=plan,
                    plan_runner=plan_runner,
                )
            )

        self._publish_notification(
            EventType.USER_REQUEST_RECEIVED,
            correlation_id=corr,
            source=source,
            task_id=task_id,
            payload=UserRequestPayload(
                task_id=task_id,
                instruction_chars=instruction_chars,
                has_expects=has_expects,
                max_steps=max_steps,
                max_seconds=max_seconds,
            ),
        )
        self._publish_notification(
            EventType.TASK_QUEUED,
            correlation_id=corr,
            source="supervisor",
            task_id=task_id,
            payload=TaskLifecyclePayload(
                task_id=task_id,
                state=TaskState.QUEUED.value,
                previous_state=TaskState.CREATED.value,
                generation=generation,
                revision=int(queued_snap["revision"]),
            ),
        )
        self._wake_scheduler()
        return handle

    def cancel_task(self, task_id: str, *, reason: str = "user_cancel") -> CancelAck | None:
        """Request task-level cancellation immediately without waiting for execution."""

        started_ns = time.monotonic_ns()
        with self._state_lock:
            outcome = self.registry.request_cancel(task_id, reason=reason)
            if outcome is None:
                return None
            ack, snap = outcome
            removed = []
            if ack.state is TaskState.CANCELLED and ack.newly_requested:
                removed = [item for item in self._pending if item.task_id == task_id]
                self._pending = [item for item in self._pending if item.task_id != task_id]
        self._resolve_cancelled(removed, reason)
        if (
            ack.state is TaskState.CANCELLING
            and snap["execution_class"] == ExecutionClass.DESKTOP_MUTATION
            and ack.action_fence_confirmed is not True
        ):
            ack = self._fence_active(ack, int(snap["generation"]), timeout=0.5)
            if ack.action_fence_confirmed is False:
                self._fail_runtime("task_fence_failed")
        self.metrics.record_control_ack((time.monotonic_ns() - started_ns) / 1_000_000.0)
        if ack.newly_requested:
            self.metrics.record_cancel_ack(ack.ack_ms)
            self._publish_notification(
                EventType.TASK_CANCELLATION_REQUESTED,
                correlation_id=str(snap["correlation_id"]),
                source="control",
                task_id=task_id,
                payload=ControlRequestPayload(
                    target_task_id=task_id, reason=reason, revision=int(snap["revision"])
                ),
            )
        if ack.state is TaskState.CANCELLED and ack.newly_requested:
            self._publish_notification(
                EventType.TASK_CANCELLED,
                correlation_id=str(snap["correlation_id"]),
                source="supervisor",
                task_id=task_id,
                payload=TaskLifecyclePayload(
                    task_id=task_id,
                    state=TaskState.CANCELLED.value,
                    previous_state=str(snap["previous"]),
                    generation=int(snap["generation"]),
                    ok=False,
                    error_code=reason,
                    in_flight_at_cancel=False,
                    revision=int(snap["revision"]),
                ),
            )
        return ack

    def _fence_active(self, ack: CancelAck, generation: int, *, timeout: float) -> CancelAck:
        if self._on_active_cancel is None:
            return ack
        try:
            confirmed = self._on_active_cancel(generation, timeout)
        except Exception:
            confirmed = False
        if confirmed is not None:
            self.registry.record_action_fence(ack.task_id, confirmed)
        return replace(ack, action_fence_confirmed=confirmed)

    def close_admission(self) -> None:
        """Fence submission at the start of a service control transaction."""
        with self._state_lock:
            self._stopped = True

    def emergency_stop(self, source: str = "cli") -> list[CancelAck]:
        """Fence submission and cancel work before invoking independent safety handlers."""
        started_ns = time.monotonic_ns()
        reason = f"emergency_stop:{source}"
        with self._state_lock:
            self._stopped = True
            acks, queued = self._cancel_all_locked(reason)
            already_stopping = self._stop_in_progress
            self._stop_in_progress = True
        self._resolve_cancelled(queued, reason)
        if already_stopping:
            self._publish_bulk_cancelled(acks, queued)
            return [ack for ack, _ in acks]
        try:
            self.bus.publish(
                make_event(
                    EventType.EMERGENCY_STOP_REQUESTED,
                    source=source,
                    correlation_id=f"stop-{uuid.uuid4().hex[:12]}",
                    payload=SystemStopPayload(source=source, reason="emergency_stop"),
                )
            )
        finally:
            with self._state_lock:
                self._stop_in_progress = False
        self._publish_bulk_cancelled(acks, queued)
        self.metrics.record_control_ack((time.monotonic_ns() - started_ns) / 1_000_000.0)
        self._wake_scheduler()
        return [ack for ack, _ in acks]

    def resume_after_stop(self) -> None:
        """Reopen admission after the caller has authorized session resume."""
        with self._state_lock:
            if self._failed or self._shutting_down or self._stop_in_progress or self._active:
                raise RuntimeError("runtime cannot resume yet")
            self._stopped = False

    def _next_ready_locked(self) -> _QueuedItem | None:
        for first in self._pending:
            if not first.ready:
                continue
            lane = first.execution_class
            active = sum(item.execution_class == lane for item in self._active.values())
            if active >= _WORKER_LIMITS[lane]:
                continue
            item = first
            if not first.high_priority and self._high_streak[lane] < _MAX_HIGH_PRIORITY_BURST:
                item = next(
                    (
                        other
                        for other in self._pending
                        if (other.execution_class == lane and other.high_priority and other.ready)
                    ),
                    first,
                )
            self._high_streak[lane] = self._high_streak[lane] + 1 if item is not first else 0
            self._pending.remove(item)
            return item
        return None

    async def _scheduler_loop(self, stop_async: asyncio.Event, sched_wake: asyncio.Event) -> None:
        while True:
            sched_wake.clear()
            submit_error: BaseException | None = None
            with self._state_lock:
                self._wake_pending = False
                if self._shutting_down or stop_async.is_set():
                    return
                item = None if self._stopped else self._next_ready_locked()
                if item is not None:
                    if item.execution_class is ExecutionClass.DESKTOP_MUTATION:
                        if item.generation <= self._last_desktop_generation:
                            item.generation = self.registry.refresh_generation(item.task_id)
                        self._last_desktop_generation = item.generation
                    if item.plan is not None:
                        item.attempt_revision = item.plan.revision
                    started_snap = self.registry.mark_running(item.task_id)
                    if started_snap is not None:
                        self._active[item.task_id] = item
                        assert self._executor is not None
                        # Schedule under the admission lock so shutdown cannot lose a dequeued item.
                        try:
                            self._executor.submit(self._run_item, item, started_snap)
                        except BaseException as exc:
                            self._stopped = True
                            self._active.pop(item.task_id)
                            failed_snap = self.registry.finish(
                                item.task_id, ok=False, error_code="scheduler_failed"
                            )
                            submit_error = exc
            if item is None:
                await sched_wake.wait()
                continue
            if started_snap is None:
                self._resolve_cancelled([item], "task_cancelled")
                continue
            if submit_error is not None:
                item.handle._resolve(TaskOutcome(None, False, "scheduler_failed"))
                self._publish_terminal(item, failed_snap)
                raise submit_error
            if started_snap["queue_wait_ms"] is not None:
                self.metrics.record_queue_wait(float(started_snap["queue_wait_ms"]))

    def _run_item(self, item: _QueuedItem, started_snap: dict[str, Any]) -> None:
        outcome = TaskOutcome(None, False, "execution_worker_failed")
        try:
            try:
                self._publish_notification(
                    EventType.TASK_STARTED,
                    correlation_id=item.correlation_id,
                    task_id=item.task_id,
                    payload=TaskLifecyclePayload(
                        task_id=item.task_id,
                        state=TaskState.RUNNING.value,
                        previous_state=TaskState.QUEUED.value,
                        generation=item.generation,
                        revision=int(started_snap["revision"]),
                    ),
                )
                outcome = self._execute_item(item)
            except BaseException as exc:
                self.metrics.record_service_failure()
                outcome = TaskOutcome(None, False, type(exc).__name__, item.token.is_cancelled)
                if item.execution_class is ExecutionClass.DESKTOP_MUTATION:
                    self._fail_runtime("execution_worker_failed")
            if item.plan is not None:
                outcome, requeued = self._advance_plan(item, outcome)
                if requeued:
                    return
            outcome = self._finish_item(item, outcome)
        finally:
            with self._workers_changed:
                if self._active.get(item.task_id) is item:
                    self._active.pop(item.task_id, None)
                    item.handle._resolve(outcome)
                self._workers_changed.notify_all()
            self._wake_scheduler()

    def _advance_plan(self, item: _QueuedItem, outcome: TaskOutcome) -> tuple[TaskOutcome, bool]:
        plan = item.plan
        assert plan is not None
        with self._workers_changed:
            self._workers_changed.wait_for(lambda: not item.replan_fencing)
            plan.executed_actions += outcome.executed_actions
            plan.model_calls += outcome.model_calls
            step = plan.remaining[0] if plan.remaining else None
            if step is not None:
                if outcome.ok or outcome.executed_actions:
                    plan.attempted_instructions.add(step.instruction.casefold())
                if (
                    item.execution_class is ExecutionClass.DESKTOP_MUTATION
                    and outcome.error_code != "plan_repeated_step"
                ):
                    plan.effects.append(
                        {
                            "step_id": step.id,
                            "revision": item.attempt_revision,
                            "generation": item.generation,
                            "executed_actions": outcome.executed_actions,
                            "status": "verified" if outcome.ok else "possibly_committed",
                            "audit_reconciled": outcome.effects_reconciled,
                        }
                    )
                if outcome.ok and (
                    not item.token.is_cancelled
                    or item.execution_class is ExecutionClass.DESKTOP_MUTATION
                ):
                    plan.completed.append(
                        {
                            "step_id": step.id,
                            "instruction": step.instruction,
                            "revision": item.attempt_revision,
                            "verified": True,
                            **(
                                {
                                    "predicates": [
                                        type(predicate).__name__ for predicate in step.expects
                                    ]
                                }
                                if step.expects
                                else {}
                            ),
                        }
                    )
                    if item.execution_class is ExecutionClass.BACKGROUND_READ_ONLY:
                        try:
                            encoded = json.dumps(outcome.value, ensure_ascii=True)
                            if len(encoded) <= 1024:
                                plan.completed[-1]["result_json"] = encoded
                        except TypeError, ValueError, RecursionError:
                            pass
                    plan.remaining.pop(0)
            record = self.registry.get(item.task_id)
            assert record is not None
            if record["state"] == "running" and not self._stopped and not self._shutting_down:
                if (
                    plan.pending is not None
                    and (outcome.ok or item.token.reason == "plan_superseded")
                    and outcome.error_code
                    not in {
                        "in_doubt",
                        "execution_failed",
                        "daemon_unavailable",
                        "plan_budget_exhausted",
                        "plan_repeated_step",
                    }
                ):
                    plan.apply(plan.pending)
                    modification = plan.modifications[-1]
                    modification["status"] = "applied"
                    modification["replan_ms"] = round(
                        (time.monotonic_ns() - modification["received_ns"]) / 1e6, 3
                    )
                    # A revised plan may continue only after the old worker quiesces.
                    outcome = TaskOutcome(None, True)
                if outcome.ok and plan.remaining:
                    token = self.registry.requeue_plan(item.task_id)
                    generation = self.registry.refresh_generation(item.task_id)
                    self._active.pop(item.task_id, None)
                    self._pending.append(
                        replace(
                            item,
                            generation=generation,
                            token=token,
                            paused_at=time.monotonic() if record["pause_requested"] else None,
                        )
                    )
                    return outcome, True
            plan.terminal = True
            if plan.pending is not None:
                plan.modifications[-1]["status"] = "aborted"
            plan.pending = None
            if item.token.is_cancelled and not outcome.ok:
                outcome = replace(outcome, cancelled=True)
            return replace(
                outcome, executed_actions=plan.executed_actions, model_calls=plan.model_calls
            ), False

    def _execute_item(self, item: _QueuedItem) -> TaskOutcome:
        lease: DesktopLease | None = None
        if item.execution_class is ExecutionClass.DESKTOP_MUTATION:
            lease = self.ownership.try_acquire(item.task_id, item.generation, token=item.token)
            if lease is None:
                return TaskOutcome(
                    None,
                    False,
                    item.token.reason or "ownership_unavailable",
                    item.token.is_cancelled,
                )

        def may_run() -> bool:
            if item.token.is_cancelled:
                return False
            with self._state_lock:
                return self._active.get(item.task_id) is item and not (
                    self._stopped or self._shutting_down or item.token.is_cancelled
                )

        def is_allowed() -> bool:
            return (
                lease is not None
                and may_run()
                and self.ownership.is_held_by(item.task_id, item.generation)
            )

        def report_phase(phase: str) -> None:
            snap = self.registry.update_phase(item.task_id, phase)
            if snap is None:
                return
            self._publish_notification(
                EventType.TASK_PROGRESS_UPDATED,
                correlation_id=item.correlation_id,
                source="agent",
                task_id=item.task_id,
                payload=TaskProgressPayload(
                    task_id=item.task_id,
                    phase=snap["phase"],
                    generation=item.generation,
                    revision=int(snap["revision"]),
                    waiting_for=snap["waiting_for"],
                ),
            )
            if item.on_phase is not None:
                try:
                    item.on_phase(phase)
                except Exception:
                    self.metrics.record_service_failure()

        def wait_for_fence() -> None:
            with self._workers_changed:
                self._workers_changed.wait_for(lambda: not item.replan_fencing)

        ctx = TaskExecutionContext(
            task_id=item.task_id,
            correlation_id=item.correlation_id,
            generation=item.generation,
            token=item.token,
            is_execution_allowed=is_allowed,
            register_model_cancel=item.token.register_async_event,
            report_phase=report_phase,
            wait_for_fence=wait_for_fence,
        )
        try:
            if not (may_run() if lease is None else is_allowed()):
                return TaskOutcome(None, False, item.token.reason or "task_cancelled", True)
            if item.plan is not None and item.plan_runner is not None:
                if not item.plan.remaining:
                    return TaskOutcome(None, True)
                step = item.plan.remaining[0]
                # The superseded worker may have acted after a revision was accepted.
                if step.instruction.casefold() in item.plan.attempted_instructions:
                    return TaskOutcome(None, False, "plan_repeated_step")
                return item.plan_runner(ctx, item.plan, step)
            return item.runner(ctx)
        except Exception as exc:
            self.metrics.record_service_failure()
            return TaskOutcome(
                value=None,
                ok=False,
                error_code=type(exc).__name__,
                cancelled=item.token.is_cancelled,
            )
        finally:
            if lease is not None:
                self.ownership.release(lease)

    def _finish_item(self, item: _QueuedItem, outcome: TaskOutcome) -> TaskOutcome:
        background = item.execution_class is ExecutionClass.BACKGROUND_READ_ONLY
        result_json = None
        if background and outcome.ok:
            try:
                result_json = json.dumps(outcome.value, ensure_ascii=True)
            except TypeError, ValueError, RecursionError:
                outcome = TaskOutcome(None, False, "invalid_result")
            if result_json is not None and len(result_json) > MAX_TASK_RESULT_BYTES:
                outcome = TaskOutcome(None, False, "result_too_large")
                result_json = None
        with self._state_lock:
            # Read-only success carries no committed desktop effect. Cancellation wins
            # over any late output, including during the first step of service stop.
            if item.execution_class is not ExecutionClass.DESKTOP_MUTATION and (
                item.token.is_cancelled or self._stopped or self._shutting_down
            ):
                self.registry.request_cancel(item.task_id, reason="task_cancelled")
                outcome = TaskOutcome(None, False, item.token.reason or "task_cancelled", True)
                result_json = None
            snap = self.registry.finish(
                item.task_id,
                ok=outcome.ok,
                error_code=outcome.error_code,
                executed_actions=outcome.executed_actions,
                model_calls=outcome.model_calls,
                route_kind=outcome.route_kind,
                cancelled=outcome.cancelled,
                result_json=result_json,
            )
        if snap["execution_ms"] is not None:
            self.metrics.record_task_exec(float(snap["execution_ms"]))
        if snap["cancel_complete_ms"] is not None:
            self.metrics.record_cancel_complete(float(snap["cancel_complete_ms"]))
        self._publish_terminal(item, snap)
        return replace(
            outcome,
            ok=bool(snap["ok"]),
            error_code=snap["error_code"],
            cancelled=snap["state"] == TaskState.CANCELLED.value,
        )

    def _publish_terminal(self, item: _QueuedItem, snap: dict[str, Any]) -> None:
        if snap.get("ignored"):
            return
        state = TaskState(snap["state"])
        ev_type = (
            EventType.TASK_COMPLETED
            if state is TaskState.COMPLETED
            else EventType.TASK_CANCELLED
            if state is TaskState.CANCELLED
            else EventType.TASK_FAILED
        )
        self._publish_notification(
            ev_type,
            correlation_id=item.correlation_id,
            source="supervisor",
            task_id=item.task_id,
            payload=TaskLifecyclePayload(
                task_id=item.task_id,
                state=state.value,
                previous_state=str(snap["previous"]),
                generation=item.generation,
                ok=bool(snap["ok"]),
                error_code=snap["error_code"],
                executed_actions=int(snap["executed_actions"]),
                model_calls=int(snap["model_calls"]),
                in_flight_at_cancel=bool(snap["in_flight_at_cancel"]),
                revision=int(snap["revision"]),
            ),
        )

    async def _lag_monitor_loop(self, stop_async: asyncio.Event) -> None:
        while not stop_async.is_set():
            target = time.monotonic() + self._lag_probe_interval_s
            try:
                await asyncio.wait_for(stop_async.wait(), timeout=self._lag_probe_interval_s)
                return
            except TimeoutError:
                lag_ms = max(0.0, (time.monotonic() - target) * 1000.0)
                self.metrics.record_loop_lag(lag_ms)

    async def _heartbeat_loop(self, stop_async: asyncio.Event) -> None:
        heartbeat = self._idle_heartbeat
        if heartbeat is None:
            return
        while not stop_async.is_set():
            try:
                await asyncio.wait_for(stop_async.wait(), timeout=self._heartbeat_interval_s)
                return
            except TimeoutError:
                pass
            if self._can_run_heartbeat is not None and not self._can_run_heartbeat():
                continue
            try:
                await asyncio.to_thread(heartbeat)
            except Exception as exc:
                self.metrics.record_service_failure()
                self._publish_notification(
                    EventType.SERVICE_FAILED,
                    correlation_id="heartbeat",
                    source="idle-heartbeat",
                    payload=ServiceEventPayload(
                        service_name="idle-heartbeat",
                        detail=type(exc).__name__,
                        recoverable=False,
                    ),
                )
                self._fail_runtime("heartbeat_failed")
                return

    def shutdown(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Cancel work and join owned threads within a single deadline."""
        with self._lifecycle_lock:
            return self._shutdown_locked(timeout=timeout)

    def _shutdown_locked(self, *, timeout: float | None) -> dict[str, Any]:
        started_ns = time.monotonic_ns()
        wait_s = self._shutdown_timeout_s if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + wait_s
        with self._state_lock:
            self._shutting_down = True
            thread, dispatcher, executor = self._thread, self._dispatcher, self._executor
            acks, queued = self._cancel_all_locked("shutdown")
            active_record = next(
                (
                    snap
                    for _, snap in acks
                    if snap["execution_class"] == ExecutionClass.DESKTOP_MUTATION
                    and snap["in_flight_at_cancel"]
                ),
                None,
            )
        self._resolve_cancelled(queued, "shutdown")
        self._publish_bulk_cancelled(acks, queued)
        self.bus.publish(
            make_event(
                EventType.SHUTDOWN_REQUESTED,
                source="supervisor",
                correlation_id="shutdown",
                payload=SystemStopPayload(source="supervisor", reason="shutdown"),
            )
        )
        action_fence_confirmed = None
        if active_record is not None:
            for ack, _ in acks:
                if (
                    ack.task_id == active_record["task_id"]
                    and ack.action_fence_confirmed is not True
                ):
                    ack = self._fence_active(
                        ack,
                        int(active_record["generation"]),
                        timeout=max(0.001, min(0.5, deadline - time.monotonic())),
                    )
                if ack.task_id == active_record["task_id"]:
                    action_fence_confirmed = ack.action_fence_confirmed
        self._wake_stop()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self._stop_dispatcher()
        if dispatcher is not None and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._workers_changed:
            self._workers_changed.wait_for(
                lambda: not self._active, timeout=max(0.0, deadline - time.monotonic())
            )
            unresolved = list(self._active)
            services = [
                worker.name
                for worker in (thread, dispatcher)
                if worker is not None and worker.is_alive()
            ]
            clean = not unresolved and not services
        if executor is not None and clean:
            executor.shutdown(wait=True, cancel_futures=True)
        duration_ms = (time.monotonic_ns() - started_ns) / 1_000_000.0
        self.metrics.record_shutdown(duration_ms)
        report = {
            "clean": clean,
            "unresolved_tasks": unresolved,
            "unresolved_services": services,
            "action_fence_confirmed": action_fence_confirmed,
            "shutdown_ms": round(duration_ms, 3),
        }
        with self._state_lock:
            self._running = False
            if clean:
                self._thread = None
                self._dispatcher = None
                self._executor = None
            self._unresolved_workers = unresolved + services
            self._last_shutdown_report = report
        return report

    def close(self) -> None:
        self.shutdown()
        self._safety_unregister()

    def set_background_queue_limit(self, limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError("background queue limit must be 1–16")
        with self._state_lock:
            self._queue_limits[ExecutionClass.BACKGROUND_READ_ONLY] = limit

    def _execution_lanes_locked(self) -> dict[str, dict[str, int]]:
        return {
            lane.value: {
                "active": sum(item.execution_class == lane for item in self._active.values()),
                "limit": limit,
                "queued": sum(
                    item.execution_class == lane and item.paused_at is None
                    for item in self._pending
                ),
                "paused": sum(
                    item.execution_class == lane and item.paused_at is not None
                    for item in self._pending
                ),
                "queue_limit": self._queue_limits[lane],
            }
            for lane, limit in _WORKER_LIMITS.items()
        }

    def desktop_health(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "lanes": self._execution_lanes_locked(),
                "stopped": self._stopped,
                "runtime_failed": self._failed,
                "unresolved_workers": list(self._unresolved_workers),
            }

    def status_snapshot(self) -> dict[str, Any]:
        """Return a sanitized runtime status snapshot suitable for IPC/UI."""

        with self._state_lock:
            running = self._running and not self._shutting_down and not self._failed
            shutting_down = self._shutting_down
            active_task_id = next(
                (
                    item.task_id
                    for item in self._active.values()
                    if item.execution_class is ExecutionClass.DESKTOP_MUTATION
                ),
                None,
            )
            resources = self._execution_lanes_locked()
            stopped = self._stopped
            failed = self._failed
            unresolved = list(self._unresolved_workers)
        return {
            "running": running,
            "stopped": stopped,
            "failed": failed,
            "shutting_down": shutting_down,
            "active_task_id": active_task_id,
            "execution_lanes": resources,
            "unresolved_workers": unresolved,
            "tasks": self.registry.counts(),
            "events": self.bus.snapshot(),
            "desktop_ownership": self.ownership.snapshot(),
            "metrics": self.metrics.snapshot(),
        }


__all__ = [
    "AgentSupervisor",
    "SubmittedTask",
    "TaskExecutionContext",
    "TaskOutcome",
    "TaskRunner",
]
