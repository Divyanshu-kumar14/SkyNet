"""Structured asyncio AgentSupervisor coordinating tasks, events, ownership, and shutdown."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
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
        self._on_active_cancel = on_active_cancel
        self._idle_heartbeat = idle_heartbeat
        self._can_run_heartbeat = can_run_heartbeat

        self._state_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._pending: deque[_QueuedItem] = deque()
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
        self._active_task_id: str | None = None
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
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skynet-exec")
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

    def _stop_dispatcher(self) -> None:
        with self._state_lock:
            loop, stop = self._dispatch_loop, self._dispatch_stop
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass

    def _cancel_all_locked(self, reason: str) -> tuple[list[CancelAck], list[_QueuedItem]]:
        # State -> registry -> token. No event callbacks or handle resolution here.
        acks = [ack for ack, _ in self.registry.cancel_all(reason=reason)]
        queued = list(self._pending)
        self._pending.clear()
        return acks, queued

    @staticmethod
    def _resolve_cancelled(items: list[_QueuedItem], reason: str) -> None:
        for item in items:
            item.handle._resolve(TaskOutcome(None, False, item.token.reason or reason, True))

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

        corr = correlation_id or uuid.uuid4().hex
        with self._state_lock:
            if not self._running or self._shutting_down or self._stopped:
                raise RuntimeError("supervisor is not accepting work")
            if len(self._pending) >= self._max_queued_tasks:
                raise TaskQueueFullError(f"task queue is full (capacity={self._max_queued_tasks})")
            record, token = self.registry.create(correlation_id=corr, source=source)
            task_id = record.task_id
            generation = record.generation
            self.registry.mark_queued(task_id)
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
                self._pending = deque(item for item in self._pending if item.task_id != task_id)
        self._resolve_cancelled(removed, reason)
        if ack.state is TaskState.CANCELLING and ack.action_fence_confirmed is not True:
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
                payload=ControlRequestPayload(target_task_id=task_id, reason=reason),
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
            return acks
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
        self.metrics.record_control_ack((time.monotonic_ns() - started_ns) / 1_000_000.0)
        self._wake_scheduler()
        return acks

    def resume_after_stop(self) -> None:
        """Reopen admission after the caller has authorized session resume."""
        with self._state_lock:
            if (
                self._failed
                or self._shutting_down
                or self._stop_in_progress
                or self._active_task_id
            ):
                raise RuntimeError("runtime cannot resume yet")
            self._stopped = False

    async def _scheduler_loop(self, stop_async: asyncio.Event, sched_wake: asyncio.Event) -> None:
        while True:
            sched_wake.clear()
            submit_error: BaseException | None = None
            with self._state_lock:
                if self._shutting_down or stop_async.is_set():
                    return
                item = self._pending.popleft() if self._pending else None
                if item is not None:
                    started_snap = self.registry.mark_running(item.task_id)
                    if started_snap is not None:
                        self._active_task_id = item.task_id
                        assert self._executor is not None
                        # Schedule under the admission lock so shutdown cannot lose a dequeued item.
                        try:
                            future = self._executor.submit(self._run_item, item)
                        except BaseException as exc:
                            self._active_task_id = None
                            submit_error = exc
            if item is None:
                await sched_wake.wait()
                continue
            if started_snap is None:
                self._resolve_cancelled([item], "task_cancelled")
                continue
            if submit_error is not None:
                self.registry.finish(item.task_id, ok=False, error_code="scheduler_failed")
                item.handle._resolve(TaskOutcome(None, False, "scheduler_failed"))
                raise submit_error
            if started_snap["queue_wait_ms"] is not None:
                self.metrics.record_queue_wait(float(started_snap["queue_wait_ms"]))
            await asyncio.shield(asyncio.wrap_future(future))

    def _run_item(self, item: _QueuedItem) -> None:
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
                ),
            )
            outcome = self._execute_item(item)
        except BaseException as exc:
            self.metrics.record_service_failure()
            outcome = TaskOutcome(None, False, type(exc).__name__, item.token.is_cancelled)
            self.registry.finish(
                item.task_id, ok=False, error_code=outcome.error_code, cancelled=outcome.cancelled
            )
            self._fail_runtime("execution_worker_failed")
        finally:
            with self._state_lock:
                self._active_task_id = None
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
            self._publish_notification(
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
            if not is_allowed():
                outcome = TaskOutcome(None, False, item.token.reason or "task_cancelled", True)
            else:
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
            active_record = (
                self.registry.get(self._active_task_id) if self._active_task_id else None
            )
        self._resolve_cancelled(queued, "shutdown")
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
            for ack in acks:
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
        with self._state_lock:
            active = self._active_task_id
            unresolved = [active] if active else []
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

    def status_snapshot(self) -> dict[str, Any]:
        """Return a sanitized runtime status snapshot suitable for IPC/UI."""

        with self._state_lock:
            running = self._running and not self._shutting_down and not self._failed
            shutting_down = self._shutting_down
            active_task_id = self._active_task_id
            stopped = self._stopped
            failed = self._failed
            unresolved = list(self._unresolved_workers)
        return {
            "running": running,
            "stopped": stopped,
            "failed": failed,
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
