"""Structured asyncio AgentSupervisor coordinating tasks, events, ownership, and shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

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
from skynet_agent.runtime.tasks import (
    TERMINAL_TASK_STATES,
    CancelAck,
    CancellationToken,
    DesktopLease,
    DesktopOwnership,
    TaskQueueFullError,
    TaskRegistry,
    TaskState,
)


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


TaskRunner = Callable[[TaskExecutionContext], TaskOutcome]


class SubmittedTask:
    """Handle returned immediately by ``AgentSupervisor.submit()``."""

    __slots__ = ("task_id", "correlation_id", "generation", "_done", "_lock", "_outcome")

    def __init__(self, task_id: str, correlation_id: str, generation: int) -> None:
        self.task_id = task_id
        self.correlation_id = correlation_id
        self.generation = generation
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._outcome: TaskOutcome | None = None

    def _resolve(self, outcome: TaskOutcome) -> None:
        with self._lock:
            if self._outcome is not None:
                return
            self._outcome = outcome
            self._done.set()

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


class AgentSupervisor:
    """Single in-process asyncio supervisor for SkyNet's Python runtime.

    Owns:
    - ``EventBus`` (with independent P0 safety bypass)
    - ``TaskRegistry`` (authoritative state machine with bounded retention)
    - ``DesktopOwnership`` (monotonic generation lease complementing ``skynetd``)
    - ``RuntimeMetrics`` (bounded latency/saturation windows)
    - A dedicated ``asyncio`` loop thread running ``asyncio.TaskGroup``
    - A single-worker ``ThreadPoolExecutor(max_workers=1)`` keeping blocking
      agent/daemon/model work off the control event loop without competing
      desktop mutators.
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
        self.registry = TaskRegistry(
            max_retained_tasks=max_retained_tasks,
            max_non_terminal_tasks=max_queued_tasks + 1,
        )
        self.ownership = DesktopOwnership()

        self._max_queued_tasks = max_queued_tasks
        self._heartbeat_interval_s = max(0.05, float(heartbeat_interval_s))
        self._lag_probe_interval_s = max(0.02, float(lag_probe_interval_s))
        self._shutdown_timeout_s = float(shutdown_timeout_s)
        self._on_emergency_stop = on_emergency_stop
        self._idle_heartbeat = idle_heartbeat
        self._can_run_heartbeat = can_run_heartbeat

        self._state_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: deque[_QueuedItem] = deque()
        self._handles: dict[str, SubmittedTask] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async: asyncio.Event | None = None
        self._sched_wake: asyncio.Event | None = None
        self._ready = threading.Event()
        self._running = False
        self._shutting_down = False
        self._start_error: BaseException | None = None
        self._active_task_id: str | None = None
        self._unresolved_workers: list[str] = []
        self._safety_unregister = self.bus.register_safety_handler(self._handle_p0_event)
        self._last_shutdown_report: dict[str, Any] | None = None

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._running and not self._shutting_down

    def _handle_critical_event_failure(self, event_name: str, _exc: BaseException) -> None:
        self.metrics.record_service_failure()
        if event_name == EventType.EMERGENCY_STOP_REQUESTED.value:
            return
        self.emergency_stop(source="critical_subscriber_failure")

    def _handle_p0_event(self, event: Any) -> None:
        if event.event_type is EventType.EMERGENCY_STOP_REQUESTED:
            if self._on_emergency_stop is not None:
                self._on_emergency_stop(event.payload.source)

    def _try_publish(
        self,
        event_type: EventType,
        *,
        correlation_id: str,
        payload: Any,
        source: str = "supervisor",
        task_id: str | None = None,
        priority: EventPriority | None = None,
    ) -> bool:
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
            return True
        except EventQueueFullError:
            return False

    def start(self, *, timeout: float = 5.0) -> None:
        """Start the supervised asyncio loop thread and wait until ready."""

        with self._state_lock:
            if self._running and not self._shutting_down:
                return
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("previous supervisor shutdown has not completed")
            self._shutting_down = False
            self._start_error = None
            self._unresolved_workers = []
            self._ready.clear()
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skynet-exec")
            thread = threading.Thread(
                target=self._run_thread, name="skynet-supervisor", daemon=True
            )
            self._thread = thread
            thread.start()

        if not self._ready.wait(timeout=timeout):
            self.shutdown(timeout=min(1.0, self._shutdown_timeout_s))
            raise RuntimeError("supervisor failed to become ready before timeout")
        if self._start_error is not None:
            exc = self._start_error
            self.shutdown(timeout=min(1.0, self._shutdown_timeout_s))
            raise RuntimeError(f"supervisor startup failed: {exc}") from exc

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._async_main())
        except BaseException as exc:  # noqa: BLE001 - captured for deterministic startup/shutdown
            with self._state_lock:
                if not self._ready.is_set():
                    self._start_error = exc
                    self._ready.set()
            self.metrics.record_service_failure()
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
            self._running = True
            self._ready.set()
        self._try_publish(
            EventType.SERVICE_STARTED,
            correlation_id="supervisor",
            payload=ServiceEventPayload(service_name="supervisor"),
        )
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self.bus.dispatch_loop(stop_async), name="event-dispatcher")
                tg.create_task(self._scheduler_loop(stop_async, sched_wake), name="task-scheduler")
                tg.create_task(self._lag_monitor_loop(stop_async), name="lag-monitor")
                if self._idle_heartbeat is not None:
                    tg.create_task(self._heartbeat_loop(stop_async), name="idle-heartbeat")
        except* asyncio.CancelledError:
            pass

    def _wake_scheduler(self) -> None:
        with self._state_lock:
            loop = self._loop
            wake = self._sched_wake
        if loop is None or wake is None:
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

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

    def _fail_queued_handle(self, task_id: str, reason: str) -> None:
        with self._pending_lock:
            handle = self._handles.pop(task_id, None)
        if handle is not None:
            handle._resolve(TaskOutcome(value=None, ok=False, error_code=reason, cancelled=True))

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
        """Accept and queue a task without blocking behind active execution."""

        with self._state_lock:
            if not self._running or self._shutting_down:
                raise RuntimeError("supervisor is not accepting work")
        corr = correlation_id or uuid.uuid4().hex
        with self._pending_lock:
            if len(self._pending) >= self._max_queued_tasks:
                raise TaskQueueFullError(f"task queue is full (capacity={self._max_queued_tasks})")
            record, token = self.registry.create(correlation_id=corr, source=source)
            task_id = record.task_id
            generation = record.generation
            self.registry.mark_queued(task_id)
            handle = SubmittedTask(task_id, corr, generation)
            self._handles[task_id] = handle
            self._pending.append(
                _QueuedItem(
                    task_id=task_id,
                    correlation_id=corr,
                    generation=generation,
                    token=token,
                    runner=runner,
                    handle=handle,
                    on_phase=on_phase,
                )
            )

        self._try_publish(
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
        self._try_publish(
            EventType.TASK_QUEUED,
            correlation_id=corr,
            source="supervisor",
            task_id=task_id,
            payload=TaskLifecyclePayload(
                task_id=task_id,
                state=TaskState.QUEUED.value,
                previous_state=TaskState.CREATED.value,
                generation=generation,
            ),
        )
        self._wake_scheduler()
        return handle

    def cancel_task(self, task_id: str, *, reason: str = "user_cancel") -> CancelAck | None:
        """Request task-level cancellation immediately without waiting for execution."""

        started_ns = time.monotonic_ns()
        outcome = self.registry.request_cancel(task_id, reason=reason)
        if outcome is None:
            return None
        ack, snap = outcome
        self.metrics.record_control_ack((time.monotonic_ns() - started_ns) / 1_000_000.0)
        if ack.newly_requested:
            self.metrics.record_cancel_ack(ack.ack_ms)
            self._try_publish(
                EventType.TASK_CANCELLATION_REQUESTED,
                correlation_id=str(snap["correlation_id"]),
                source="control",
                task_id=task_id,
                payload=ControlRequestPayload(target_task_id=task_id, reason=reason),
            )
        if ack.state is TaskState.CANCELLED and ack.newly_requested:
            self._fail_queued_handle(task_id, reason)
            self._try_publish(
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
                ),
            )
        return ack

    def emergency_stop(self, source: str = "cli") -> list[CancelAck]:
        """Independent P0 emergency-stop path bypassing ordinary queues."""

        started_ns = time.monotonic_ns()
        self.bus.publish(
            make_event(
                EventType.EMERGENCY_STOP_REQUESTED,
                source=source,
                correlation_id=f"stop-{uuid.uuid4().hex[:12]}",
                payload=SystemStopPayload(source=source, reason="emergency_stop"),
            )
        )
        reason = f"emergency_stop:{source}"
        outcomes = self.registry.cancel_all(reason=reason)
        acks: list[CancelAck] = []
        for ack, _snap in outcomes:
            acks.append(ack)
            if ack.newly_requested:
                self.metrics.record_cancel_ack(ack.ack_ms)
            if ack.state is TaskState.CANCELLED and ack.newly_requested:
                self._fail_queued_handle(ack.task_id, reason)
        self.metrics.record_control_ack((time.monotonic_ns() - started_ns) / 1_000_000.0)
        self._wake_scheduler()
        return acks

    async def _scheduler_loop(self, stop_async: asyncio.Event, sched_wake: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        while True:
            with self._pending_lock:
                item = self._pending.popleft() if self._pending else None
            if item is None:
                if stop_async.is_set():
                    return
                sched_wake.clear()
                with self._pending_lock:
                    if self._pending:
                        continue
                stop_waiter = asyncio.create_task(stop_async.wait())
                wake_waiter = asyncio.create_task(sched_wake.wait())
                try:
                    _done, pending = await asyncio.wait(
                        {stop_waiter, wake_waiter},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                except asyncio.CancelledError:
                    stop_waiter.cancel()
                    wake_waiter.cancel()
                    await asyncio.gather(stop_waiter, wake_waiter, return_exceptions=True)
                    raise
                if stop_async.is_set():
                    with self._pending_lock:
                        while self._pending:
                            stale = self._pending.popleft()
                            self.registry.request_cancel(stale.task_id, reason="shutdown")
                            self._fail_queued_handle(stale.task_id, "shutdown")
                    return
                continue

            if item.token.is_cancelled or stop_async.is_set():
                self.registry.request_cancel(
                    item.task_id, reason="shutdown" if stop_async.is_set() else "user_cancel"
                )
                self._fail_queued_handle(
                    item.task_id, "shutdown" if stop_async.is_set() else "user_cancel"
                )
                continue

            with self._state_lock:
                executor = self._executor
            if executor is None:
                self._fail_queued_handle(item.task_id, "shutdown")
                return

            started_snap = self.registry.mark_running(item.task_id)
            if started_snap is None:
                self._fail_queued_handle(item.task_id, item.token.reason or "user_cancel")
                continue

            if started_snap["queue_wait_ms"] is not None:
                self.metrics.record_queue_wait(float(started_snap["queue_wait_ms"]))
            with self._state_lock:
                self._active_task_id = item.task_id
            self._try_publish(
                EventType.TASK_STARTED,
                correlation_id=item.correlation_id,
                source="supervisor",
                task_id=item.task_id,
                payload=TaskLifecyclePayload(
                    task_id=item.task_id,
                    state=TaskState.RUNNING.value,
                    previous_state=str(started_snap["previous"]),
                    generation=item.generation,
                ),
            )
            try:
                outcome = await loop.run_in_executor(executor, self._execute_item, item)
            finally:
                with self._state_lock:
                    if self._active_task_id == item.task_id:
                        self._active_task_id = None
            with self._pending_lock:
                self._handles.pop(item.task_id, None)
            item.handle._resolve(outcome)

    def _execute_item(self, item: _QueuedItem) -> TaskOutcome:
        lease: DesktopLease | None = self.ownership.try_acquire(
            item.task_id, item.generation, token=item.token
        )
        if lease is None:
            reason = item.token.reason or "ownership_unavailable"
            snap = self.registry.finish(
                item.task_id,
                ok=False,
                error_code=reason,
                cancelled=item.token.is_cancelled,
            )
            self._publish_terminal(item, snap)
            return TaskOutcome(
                value=None,
                ok=False,
                error_code=reason,
                cancelled=item.token.is_cancelled,
            )

        def is_allowed() -> bool:
            return not item.token.is_cancelled and self.ownership.is_held_by(
                item.task_id, item.generation
            )

        def report_phase(phase: str) -> None:
            self.registry.update_phase(item.task_id, phase)
            self._try_publish(
                EventType.TASK_PROGRESS_UPDATED,
                correlation_id=item.correlation_id,
                source="agent",
                task_id=item.task_id,
                payload=TaskProgressPayload(
                    task_id=item.task_id, phase=phase, generation=item.generation
                ),
            )
            if item.on_phase is not None:
                try:
                    item.on_phase(phase)
                except Exception:
                    self.metrics.record_service_failure()

        ctx = TaskExecutionContext(
            task_id=item.task_id,
            correlation_id=item.correlation_id,
            generation=item.generation,
            token=item.token,
            is_execution_allowed=is_allowed,
            register_model_cancel=item.token.register_async_event,
            report_phase=report_phase,
        )
        try:
            outcome = item.runner(ctx)
        except Exception as exc:
            self.metrics.record_service_failure()
            outcome = TaskOutcome(
                value=None,
                ok=False,
                error_code=type(exc).__name__,
                cancelled=item.token.is_cancelled,
            )
        finally:
            self.ownership.release(lease)

        snap = self.registry.finish(
            item.task_id,
            ok=outcome.ok,
            error_code=outcome.error_code,
            executed_actions=outcome.executed_actions,
            model_calls=outcome.model_calls,
            route_kind=outcome.route_kind,
            cancelled=outcome.cancelled,
        )
        if snap["execution_ms"] is not None:
            self.metrics.record_task_exec(float(snap["execution_ms"]))
        if snap["cancel_complete_ms"] is not None:
            self.metrics.record_cancel_complete(float(snap["cancel_complete_ms"]))
        self._publish_terminal(item, snap)
        return outcome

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
        self._try_publish(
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
            with self._state_lock:
                if self._active_task_id is not None:
                    continue
            try:
                await asyncio.to_thread(heartbeat)
            except Exception as exc:
                self.metrics.record_service_failure()
                self._try_publish(
                    EventType.SERVICE_FAILED,
                    correlation_id="heartbeat",
                    source="idle-heartbeat",
                    payload=ServiceEventPayload(
                        service_name="idle-heartbeat",
                        detail=type(exc).__name__,
                        recoverable=False,
                    ),
                )

    def shutdown(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Gracefully stop accepting work, cancel active/queued tasks, and clean up."""

        started_ns = time.monotonic_ns()
        wait_s = self._shutdown_timeout_s if timeout is None else max(0.05, float(timeout))
        with self._state_lock:
            if self._thread is None and not self._running:
                return self._last_shutdown_report or {
                    "clean": True,
                    "unresolved_tasks": [],
                    "shutdown_ms": 0.0,
                }
            self._shutting_down = True
            thread = self._thread
            executor = self._executor

        self.bus.publish(
            make_event(
                EventType.SHUTDOWN_REQUESTED,
                source="supervisor",
                correlation_id=f"shutdown-{uuid.uuid4().hex[:12]}",
                payload=SystemStopPayload(source="supervisor", reason="shutdown"),
            )
        )
        for ack, _snap in self.registry.cancel_all(reason="shutdown"):
            if ack.state is TaskState.CANCELLED and ack.newly_requested:
                self._fail_queued_handle(ack.task_id, "shutdown")
        with self._pending_lock:
            while self._pending:
                item = self._pending.popleft()
                self.registry.request_cancel(item.task_id, reason="shutdown")
                self._fail_queued_handle(item.task_id, "shutdown")

        self._wake_stop()
        deadline = time.monotonic() + wait_s
        clean = True
        if thread is not None:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                clean = False
                with self._state_lock:
                    loop = self._loop
                if loop is not None:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(
                            lambda: [t.cancel() for t in asyncio.all_tasks(loop)]
                        )
                thread.join(timeout=max(0.1, min(0.5, deadline - time.monotonic())))
                clean = not thread.is_alive()

        if executor is not None:
            executor.shutdown(wait=clean, cancel_futures=True)

        unresolved = [
            rec["task_id"]
            for rec in self.registry.list_tasks(limit=256)
            if rec["state"] not in {s.value for s in TERMINAL_TASK_STATES}
        ]
        if unresolved:
            clean = False
        duration_ms = (time.monotonic_ns() - started_ns) / 1_000_000.0
        self.metrics.record_shutdown(duration_ms)
        report = {
            "clean": clean,
            "unresolved_tasks": unresolved,
            "shutdown_ms": round(duration_ms, 3),
        }
        with self._state_lock:
            self._running = False
            self._thread = None
            self._executor = None
            self._unresolved_workers = unresolved
            self._last_shutdown_report = report
        return report

    def close(self) -> None:
        self.shutdown()
        self._safety_unregister()

    def status_snapshot(self) -> dict[str, Any]:
        """Return a sanitized runtime status snapshot suitable for IPC/UI."""

        with self._state_lock:
            running = self._running and not self._shutting_down
            shutting_down = self._shutting_down
            active_task_id = self._active_task_id
            unresolved = list(self._unresolved_workers)
        return {
            "running": running,
            "shutting_down": shutting_down,
            "active_task_id": active_task_id,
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
