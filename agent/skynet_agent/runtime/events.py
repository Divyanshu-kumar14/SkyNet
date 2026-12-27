"""Immutable typed runtime events, priority queues, and backpressure.

Delivery semantics:
- Single-process in-memory broadcast to registered subscribers.
- P0 safety events bypass all queued lanes and execute synchronously on the
  caller thread against registered P0 handlers (never blocked by P1-P4 load).
- P1-P3 lanes are bounded FIFO queues that raise ``EventQueueFullError`` on
  overflow; authoritative lifecycle, control, and security events are never
  silently dropped.
- P4 telemetry / observation-hint events are explicitly lossy: keyed entries
  coalesce to latest state, and overflow drops the oldest queued entry.
- Ordering is FIFO within a single priority lane; no global cross-lane ordering
  or exactly-once delivery is claimed.
- Observational events are never authoritative task state (``TaskRegistry`` is
  the single authoritative owner).
"""

from __future__ import annotations

import asyncio
import inspect
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any

EVENT_SCHEMA_VERSION = 1


class EventPriority(IntEnum):
    """Scheduling priority from highest (P0) to lowest (P4)."""

    P0_SAFETY = 0
    P1_CONTROL = 1
    P2_USER = 2
    P3_LIFECYCLE = 3
    P4_TELEMETRY = 4


class EventType(StrEnum):
    """Supported internal runtime event types."""

    # User events
    USER_REQUEST_RECEIVED = "user.request_received"
    USER_MESSAGE_RECEIVED = "user.message_received"
    USER_CANCELLATION_REQUESTED = "user.cancellation_requested"
    USER_INTERRUPT_REQUESTED = "user.interrupt_requested"
    # Task lifecycle events
    TASK_CREATED = "task.created"
    TASK_QUEUED = "task.queued"
    TASK_STARTED = "task.started"
    TASK_PROGRESS_UPDATED = "task.progress_updated"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    TASK_CANCELLATION_REQUESTED = "task.cancellation_requested"
    TASK_CANCELLED = "task.cancelled"
    # Execution events
    ACTION_REQUESTED = "execution.action_requested"
    ACTION_STARTED = "execution.action_started"
    ACTION_COMPLETED = "execution.action_completed"
    ACTION_FAILED = "execution.action_failed"
    VERIFICATION_COMPLETED = "execution.verification_completed"
    # System events
    SERVICE_STARTED = "system.service_started"
    SERVICE_FAILED = "system.service_failed"
    RESOURCE_PRESSURE_DETECTED = "system.resource_pressure_detected"
    SHUTDOWN_REQUESTED = "system.shutdown_requested"
    EMERGENCY_STOP_REQUESTED = "system.emergency_stop_requested"


_SAFETY_EVENT_TYPES = frozenset({EventType.EMERGENCY_STOP_REQUESTED, EventType.SHUTDOWN_REQUESTED})

_DEFAULT_PRIORITY: dict[EventType, EventPriority] = {
    EventType.USER_REQUEST_RECEIVED: EventPriority.P2_USER,
    EventType.USER_MESSAGE_RECEIVED: EventPriority.P2_USER,
    EventType.USER_CANCELLATION_REQUESTED: EventPriority.P1_CONTROL,
    EventType.USER_INTERRUPT_REQUESTED: EventPriority.P1_CONTROL,
    EventType.TASK_CREATED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_QUEUED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_STARTED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_PROGRESS_UPDATED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_COMPLETED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_FAILED: EventPriority.P3_LIFECYCLE,
    EventType.TASK_CANCELLATION_REQUESTED: EventPriority.P1_CONTROL,
    EventType.TASK_CANCELLED: EventPriority.P3_LIFECYCLE,
    EventType.ACTION_REQUESTED: EventPriority.P3_LIFECYCLE,
    EventType.ACTION_STARTED: EventPriority.P3_LIFECYCLE,
    EventType.ACTION_COMPLETED: EventPriority.P3_LIFECYCLE,
    EventType.ACTION_FAILED: EventPriority.P3_LIFECYCLE,
    EventType.VERIFICATION_COMPLETED: EventPriority.P3_LIFECYCLE,
    EventType.SERVICE_STARTED: EventPriority.P3_LIFECYCLE,
    EventType.SERVICE_FAILED: EventPriority.P3_LIFECYCLE,
    EventType.RESOURCE_PRESSURE_DETECTED: EventPriority.P4_TELEMETRY,
    EventType.SHUTDOWN_REQUESTED: EventPriority.P0_SAFETY,
    EventType.EMERGENCY_STOP_REQUESTED: EventPriority.P0_SAFETY,
}


@dataclass(frozen=True, slots=True)
class EmptyPayload:
    """Marker payload carrying no extra fields."""


@dataclass(frozen=True, slots=True)
class UserRequestPayload:
    """Sanitized metadata for a submitted request (never raw instruction text)."""

    task_id: str
    instruction_chars: int
    has_expects: bool
    max_steps: int
    max_seconds: int


@dataclass(frozen=True, slots=True)
class UserMessagePayload:
    """Sanitized metadata for an incoming non-task user message."""

    message_kind: str
    char_count: int


@dataclass(frozen=True, slots=True)
class ControlRequestPayload:
    """Metadata for task cancellation or user interruption requests."""

    target_task_id: str | None
    reason: str
    revision: int = 0


@dataclass(frozen=True, slots=True)
class TaskLifecyclePayload:
    """Authoritative-mirror metadata for task lifecycle notifications."""

    task_id: str
    state: str
    previous_state: str | None
    generation: int
    ok: bool | None = None
    error_code: str | None = None
    executed_actions: int | None = None
    model_calls: int | None = None
    in_flight_at_cancel: bool = False
    revision: int = 0


@dataclass(frozen=True, slots=True)
class TaskProgressPayload:
    """Lightweight phase update for an active task."""

    task_id: str
    phase: str
    generation: int
    revision: int = 0
    waiting_for: str | None = None


@dataclass(frozen=True, slots=True)
class ActionEventPayload:
    """Sanitized metadata for an action lifecycle milestone."""

    action_id: str
    action_kind: str
    generation: int
    ok: bool | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class VerificationPayload:
    """Outcome summary for post-action verification."""

    task_id: str
    ok: bool
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ServiceEventPayload:
    """Lifecycle or error metadata for a supervised service."""

    service_name: str
    detail: str | None = None
    recoverable: bool = False


@dataclass(frozen=True, slots=True)
class ResourcePressurePayload:
    """Lossy observational resource-pressure indicator."""

    resource: str
    utilization: float
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class SystemStopPayload:
    """Emergency-stop or shutdown trigger metadata."""

    source: str
    reason: str | None = None


EventPayload = (
    EmptyPayload
    | UserRequestPayload
    | UserMessagePayload
    | ControlRequestPayload
    | TaskLifecyclePayload
    | TaskProgressPayload
    | ActionEventPayload
    | VerificationPayload
    | ServiceEventPayload
    | ResourcePressurePayload
    | SystemStopPayload
)

_ALLOWED_PAYLOAD_TYPES: tuple[type[Any], ...] = (
    EmptyPayload,
    UserRequestPayload,
    UserMessagePayload,
    ControlRequestPayload,
    TaskLifecyclePayload,
    TaskProgressPayload,
    ActionEventPayload,
    VerificationPayload,
    ServiceEventPayload,
    ResourcePressurePayload,
    SystemStopPayload,
)


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """Immutable internal event envelope carried by ``EventBus``."""

    event_id: str
    event_type: EventType
    priority: EventPriority
    source: str
    correlation_id: str
    payload: EventPayload
    monotonic_ns: int = field(default_factory=time.monotonic_ns)
    wall_time_ns: int = field(default_factory=time.time_ns)
    schema_version: int = EVENT_SCHEMA_VERSION
    task_id: str | None = None
    causation_id: str | None = None
    coalesce_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, EventType):
            raise TypeError(f"event_type must be EventType, got {type(self.event_type).__name__}")
        if not isinstance(self.priority, EventPriority):
            raise TypeError(f"priority must be EventPriority, got {type(self.priority).__name__}")
        if self.event_type in _SAFETY_EVENT_TYPES and self.priority is not EventPriority.P0_SAFETY:
            raise ValueError(f"{self.event_type} must use EventPriority.P0_SAFETY")
        if self.priority is EventPriority.P0_SAFETY and self.event_type not in _SAFETY_EVENT_TYPES:
            raise ValueError(f"only safety event types may use P0_SAFETY, got {self.event_type}")
        if not isinstance(self.payload, _ALLOWED_PAYLOAD_TYPES):
            raise TypeError(f"unsupported payload type {type(self.payload).__name__}")
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string")
        if not isinstance(self.correlation_id, str) or not self.correlation_id.strip():
            raise ValueError("correlation_id must be a non-empty string")
        if type(self.schema_version) is not int or self.schema_version != EVENT_SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version {self.schema_version!r}")
        if type(self.monotonic_ns) is not int or self.monotonic_ns < 0:
            raise ValueError("monotonic_ns must be a non-negative int")
        if type(self.wall_time_ns) is not int or self.wall_time_ns < 0:
            raise ValueError("wall_time_ns must be a non-negative int")
        if self.coalesce_key is not None and self.priority is not EventPriority.P4_TELEMETRY:
            raise ValueError("coalesce_key is only permitted for lossy P4_TELEMETRY events")


def make_event(
    event_type: EventType,
    *,
    source: str,
    correlation_id: str,
    payload: EventPayload,
    priority: EventPriority | None = None,
    task_id: str | None = None,
    causation_id: str | None = None,
    coalesce_key: str | None = None,
) -> RuntimeEvent:
    """Build a validated immutable ``RuntimeEvent`` with default priority."""

    resolved_priority = _DEFAULT_PRIORITY[event_type] if priority is None else priority
    return RuntimeEvent(
        event_id=uuid.uuid4().hex,
        event_type=event_type,
        priority=resolved_priority,
        source=source,
        correlation_id=correlation_id,
        payload=payload,
        task_id=task_id,
        causation_id=causation_id,
        coalesce_key=coalesce_key,
    )


class EventQueueFullError(RuntimeError):
    """Raised when a non-lossy bounded priority queue cannot accept an event."""

    def __init__(self, priority: EventPriority, capacity: int) -> None:
        super().__init__(f"event queue {priority.name} is full (capacity={capacity})")
        self.priority = priority
        self.capacity = capacity


EventHandler = Callable[[RuntimeEvent], None | Awaitable[None]]
SafetyHandler = Callable[[RuntimeEvent], None]
CriticalFailureHook = Callable[[str, BaseException], None]


@dataclass(slots=True)
class _Subscriber:
    sub_id: int
    handler: EventHandler
    event_types: frozenset[EventType] | None
    priorities: frozenset[EventPriority] | None
    critical: bool


@dataclass(slots=True)
class _ObserverWorker:
    mailbox: queue.Queue[RuntimeEvent | None]
    stopped: threading.Event
    thread: threading.Thread
    async_task: tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None


_MAX_SUBSCRIBERS = 16
_OBSERVER_MAILBOX_CAPACITY = 256


class Subscription:
    """Handle returned by ``EventBus.subscribe`` with idempotent cleanup."""

    __slots__ = ("_bus", "_sub_id", "_active")

    def __init__(self, bus: EventBus, sub_id: int) -> None:
        self._bus = bus
        self._sub_id = sub_id
        self._active = True

    def unsubscribe(self) -> None:
        if not self._active:
            return
        self._active = False
        self._bus._remove_subscriber(self._sub_id)

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.unsubscribe()


_DEFAULT_CAPACITIES: dict[EventPriority, int] = {
    EventPriority.P1_CONTROL: 64,
    EventPriority.P2_USER: 128,
    EventPriority.P3_LIFECYCLE: 512,
    EventPriority.P4_TELEMETRY: 256,
}

# Weighted per-slice burst quotas avoid starving lower priorities under load.
_SLICE_QUOTAS: tuple[tuple[EventPriority, int], ...] = (
    (EventPriority.P1_CONTROL, 8),
    (EventPriority.P2_USER, 4),
    (EventPriority.P3_LIFECYCLE, 4),
    (EventPriority.P4_TELEMETRY, 2),
)


class EventBus:
    """Thread-safe bounded priority event bus with an independent P0 bypass.

    Safe to call ``publish()`` from socket threads, worker threads, or the
    attached ``asyncio`` loop thread. Only ``dispatch_loop()`` runs on the
    supervisor event loop.
    """

    def __init__(
        self,
        *,
        capacities: dict[EventPriority, int] | None = None,
        p0_history_size: int = 64,
        on_critical_failure: CriticalFailureHook | None = None,
        on_enqueue: Callable[[EventPriority, float], None] | None = None,
        on_dispatch: Callable[[EventPriority, float], None] | None = None,
        on_drop: Callable[[EventPriority], None] | None = None,
        on_coalesce: Callable[[], None] | None = None,
        on_saturation: Callable[[EventPriority], None] | None = None,
    ) -> None:
        merged = dict(_DEFAULT_CAPACITIES)
        if capacities is not None:
            for prio, cap in capacities.items():
                if prio is EventPriority.P0_SAFETY:
                    raise ValueError("P0_SAFETY bypasses queues and has no queue capacity")
                if type(cap) is not int or cap <= 0:
                    raise ValueError(f"capacity for {prio.name} must be a positive int")
                merged[prio] = cap
        if type(p0_history_size) is not int or p0_history_size <= 0:
            raise ValueError("p0_history_size must be a positive int")

        self._lock = threading.Lock()
        self._capacities = merged
        self._queues: dict[EventPriority, deque[tuple[RuntimeEvent, int]]] = {
            prio: deque() for prio in merged
        }
        self._p4_coalesced: dict[str, tuple[RuntimeEvent, int]] = {}
        self._p0_history: deque[RuntimeEvent] = deque(maxlen=p0_history_size)
        self._p0_handlers: list[tuple[int, SafetyHandler]] = []
        self._subscribers: list[_Subscriber] = []
        self._next_sub_id = 1
        self._subscriber_errors = 0
        self._subscriber_overflows = 0
        self._observer_workers: dict[int, _ObserverWorker] = {}
        self._dropped_p4 = 0
        self._coalesced_p4 = 0
        self._saturated: dict[EventPriority, int] = {prio: 0 for prio in merged}
        self._peak_depth: dict[EventPriority, int] = {prio: 0 for prio in merged}

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._on_critical_failure = on_critical_failure
        self._on_enqueue = on_enqueue
        self._on_dispatch = on_dispatch
        self._on_drop = on_drop
        self._on_coalesce = on_coalesce
        self._on_saturation = on_saturation

    def attach_loop(self, loop: asyncio.AbstractEventLoop, wake_event: asyncio.Event) -> None:
        """Bind the dispatcher loop and wake event before starting ``dispatch_loop``."""

        with self._lock:
            self._loop = loop
            self._wake_event = wake_event
            if self._has_pending_locked():
                wake_event.set()

    def detach_loop(self) -> None:
        with self._lock:
            self._loop = None
            self._wake_event = None

    def register_safety_handler(self, handler: SafetyHandler) -> Callable[[], None]:
        """Register an out-of-band P0 handler executed synchronously on publish."""

        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            self._p0_handlers.append((sub_id, handler))

        def remove() -> None:
            with self._lock:
                self._p0_handlers = [item for item in self._p0_handlers if item[0] != sub_id]

        return remove

    def subscribe(
        self,
        handler: EventHandler,
        *,
        event_types: frozenset[EventType] | None = None,
        priorities: frozenset[EventPriority] | None = None,
        critical: bool = False,
    ) -> Subscription:
        """Subscribe to non-P0 events (or observational P0 notifications)."""

        with self._lock:
            self._reap_observers_locked()
            live = {sub.sub_id for sub in self._subscribers} | self._observer_workers.keys()
            if len(live) >= _MAX_SUBSCRIBERS:
                raise RuntimeError("event subscriber capacity exhausted")
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            self._subscribers.append(
                _Subscriber(
                    sub_id=sub_id,
                    handler=handler,
                    event_types=event_types,
                    priorities=priorities,
                    critical=critical,
                )
            )
        return Subscription(self, sub_id)

    def _remove_subscriber(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers = [sub for sub in self._subscribers if sub.sub_id != sub_id]
            worker = self._observer_workers.get(sub_id)
            if worker is not None:
                self._stop_observer_locked(worker)
            self._reap_observers_locked()

    def _reap_observers_locked(self) -> None:
        self._observer_workers = {
            sub_id: worker
            for sub_id, worker in self._observer_workers.items()
            if worker.thread.is_alive()
        }

    @staticmethod
    def _stop_observer_locked(worker: _ObserverWorker) -> None:
        if worker.stopped.is_set():
            return
        worker.stopped.set()
        if worker.async_task is not None:
            loop, task = worker.async_task
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass
        while True:
            try:
                worker.mailbox.get_nowait()
            except queue.Empty:
                break
        worker.mailbox.put_nowait(None)

    def _observer_loop(
        self, sub: _Subscriber, mailbox: queue.Queue[RuntimeEvent | None], stopped: threading.Event
    ) -> None:
        async def await_result(result: Awaitable[None]) -> None:
            task = asyncio.current_task()
            assert task is not None
            with self._lock:
                worker = self._observer_workers[sub.sub_id]
                worker.async_task = (asyncio.get_running_loop(), task)
                if stopped.is_set():
                    task.cancel()
            try:
                await result
            finally:
                with self._lock:
                    worker.async_task = None

        runner = asyncio.Runner()
        try:
            while not stopped.is_set():
                event = mailbox.get()
                if event is None or stopped.is_set():
                    return
                try:
                    result = sub.handler(event)
                    if inspect.isawaitable(result):
                        runner.run(await_result(result))
                except asyncio.CancelledError:
                    if stopped.is_set():
                        return
                    with self._lock:
                        self._subscriber_errors += 1
                except BaseException:
                    with self._lock:
                        self._subscriber_errors += 1
        finally:
            runner.close()

    def _enqueue_observer(self, sub: _Subscriber, event: RuntimeEvent) -> None:
        with self._lock:
            if sub not in self._subscribers:
                return
            worker = self._observer_workers.get(sub.sub_id)
            if worker is None:
                mailbox: queue.Queue[RuntimeEvent | None] = queue.Queue(_OBSERVER_MAILBOX_CAPACITY)
                stopped = threading.Event()
                thread = threading.Thread(
                    target=self._observer_loop,
                    args=(sub, mailbox, stopped),
                    name=f"skynet-observer-{sub.sub_id}",
                    daemon=True,
                )
                worker = _ObserverWorker(mailbox, stopped, thread)
                self._observer_workers[sub.sub_id] = worker
                try:
                    thread.start()
                except RuntimeError:
                    del self._observer_workers[sub.sub_id]
                    self._subscribers.remove(sub)
                    self._subscriber_overflows += 1
                    return
            try:
                worker.mailbox.put_nowait(event)
            except queue.Full:
                # Disconnect this consumer and expose a reconciliation gap.
                self._subscriber_overflows += 1
                self._subscribers.remove(sub)
                self._stop_observer_locked(worker)

    def _has_pending_locked(self) -> bool:
        return bool(self._p4_coalesced) or any(self._queues[prio] for prio in self._queues)

    def _p4_size_locked(self) -> int:
        return len(self._queues[EventPriority.P4_TELEMETRY]) + len(self._p4_coalesced)

    def _signal_wake(
        self, loop: asyncio.AbstractEventLoop | None, wake: asyncio.Event | None
    ) -> None:
        if loop is None or wake is None:
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            wake.set()
        else:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def publish(self, event: RuntimeEvent) -> None:
        """Publish an event according to its priority lane and overflow policy."""

        started_ns = time.monotonic_ns()
        if event.priority is EventPriority.P0_SAFETY:
            with self._lock:
                self._p0_history.append(event)
                safety_handlers = [handler for _, handler in self._p0_handlers]
            for safety_handler in safety_handlers:
                try:
                    safety_handler(event)
                except Exception as exc:
                    with self._lock:
                        self._subscriber_errors += 1
                    if self._on_critical_failure is not None:
                        self._on_critical_failure(event.event_type.value, exc)
            if self._on_enqueue is not None:
                self._on_enqueue(event.priority, (time.monotonic_ns() - started_ns) / 1_000_000.0)
            return

        dropped = False
        coalesced = False
        saturated = False
        raise_exc = None
        loop: asyncio.AbstractEventLoop | None = None
        wake: asyncio.Event | None = None
        with self._lock:
            cap = self._capacities[event.priority]
            queue = self._queues[event.priority]
            if event.priority is EventPriority.P4_TELEMETRY:
                if event.coalesce_key is not None:
                    if event.coalesce_key in self._p4_coalesced:
                        self._p4_coalesced[event.coalesce_key] = (event, started_ns)
                        self._coalesced_p4 += 1
                        coalesced = True
                    else:
                        if self._p4_size_locked() >= cap:
                            if queue:
                                queue.popleft()
                            else:
                                oldest_key = next(iter(self._p4_coalesced))
                                del self._p4_coalesced[oldest_key]
                            self._dropped_p4 += 1
                            self._saturated[event.priority] += 1
                            dropped = True
                            saturated = True
                        self._p4_coalesced[event.coalesce_key] = (event, started_ns)
                else:
                    if self._p4_size_locked() >= cap:
                        if queue:
                            queue.popleft()
                        elif self._p4_coalesced:
                            oldest_key = next(iter(self._p4_coalesced))
                            del self._p4_coalesced[oldest_key]
                        self._dropped_p4 += 1
                        self._saturated[event.priority] += 1
                        dropped = True
                        saturated = True
                    queue.append((event, started_ns))
                depth = self._p4_size_locked()
            else:
                if len(queue) >= cap:
                    self._saturated[event.priority] += 1
                    raise_exc = EventQueueFullError(event.priority, cap)
                    saturated = True
                else:
                    raise_exc = None
                    queue.append((event, started_ns))
                depth = len(queue)

            if depth > self._peak_depth[event.priority]:
                self._peak_depth[event.priority] = depth
            loop = self._loop
            wake = self._wake_event

        if coalesced and self._on_coalesce is not None:
            self._on_coalesce()
        if dropped and self._on_drop is not None:
            self._on_drop(event.priority)
        if saturated and self._on_saturation is not None:
            self._on_saturation(event.priority)
        if raise_exc is not None:
            raise raise_exc
        if self._on_enqueue is not None:
            self._on_enqueue(event.priority, (time.monotonic_ns() - started_ns) / 1_000_000.0)
        self._signal_wake(loop, wake)

    def _pop_slice(
        self, max_events: int | None = None
    ) -> tuple[list[tuple[RuntimeEvent, int]], bool]:
        items: list[tuple[RuntimeEvent, int]] = []
        with self._lock:
            for prio, quota in _SLICE_QUOTAS:
                if max_events is not None:
                    quota = min(quota, max_events - len(items))
                queue = self._queues[prio]
                taken = 0
                while taken < quota and queue:
                    items.append(queue.popleft())
                    taken += 1
                if prio is EventPriority.P4_TELEMETRY:
                    while taken < quota and self._p4_coalesced:
                        oldest_key = next(iter(self._p4_coalesced))
                        items.append(self._p4_coalesced.pop(oldest_key))
                        taken += 1
            more = self._has_pending_locked()
        return items, more

    def _matching_subscribers(self, event: RuntimeEvent) -> list[_Subscriber]:
        with self._lock:
            return [
                sub
                for sub in self._subscribers
                if (sub.event_types is None or event.event_type in sub.event_types)
                and (sub.priorities is None or event.priority in sub.priorities)
            ]

    async def _deliver_async(self, event: RuntimeEvent, enqueued_ns: int) -> None:
        dispatch_latency_ms = (time.monotonic_ns() - enqueued_ns) / 1_000_000.0
        if self._on_dispatch is not None:
            self._on_dispatch(event.priority, dispatch_latency_ms)
        subscribers = self._matching_subscribers(event)
        for sub in subscribers:
            if not sub.critical:
                self._enqueue_observer(sub, event)
        for sub in subscribers:
            if not sub.critical:
                continue
            try:
                result = sub.handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                with self._lock:
                    self._subscriber_errors += 1
                if sub.critical and self._on_critical_failure is not None:
                    self._on_critical_failure(event.event_type.value, exc)

    def drain_sync(self, *, max_events: int = 128) -> int:
        """Synchronously deliver queued events to sync subscribers (inline/unit mode)."""

        delivered = 0
        while delivered < max_events:
            batch, more = self._pop_slice(max_events - delivered)
            if not batch:
                break
            for event, enqueued_ns in batch:
                if self._on_dispatch is not None:
                    self._on_dispatch(
                        event.priority, (time.monotonic_ns() - enqueued_ns) / 1_000_000.0
                    )
                for sub in self._matching_subscribers(event):
                    try:
                        result = sub.handler(event)
                        if inspect.iscoroutine(result):
                            result.close()
                            raise RuntimeError("async subscriber cannot execute in drain_sync()")
                    except Exception as exc:
                        with self._lock:
                            self._subscriber_errors += 1
                        if sub.critical and self._on_critical_failure is not None:
                            self._on_critical_failure(event.event_type.value, exc)
                delivered += 1
            if not more:
                break
        return delivered

    async def dispatch_loop(self, stop_event: asyncio.Event) -> None:
        """Continuously dispatch queued events until ``stop_event`` is set and drained."""

        wake = asyncio.Event()
        loop = asyncio.get_running_loop()
        self.attach_loop(loop, wake)
        try:
            while True:
                batch, more = self._pop_slice()
                if not batch:
                    if stop_event.is_set():
                        return
                    wake.clear()
                    with self._lock:
                        has_pending = self._has_pending_locked()
                    if has_pending:
                        continue
                    stop_waiter = asyncio.create_task(stop_event.wait())
                    wake_waiter = asyncio.create_task(wake.wait())
                    try:
                        done, pending = await asyncio.wait(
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
                    if stop_event.is_set() and not self._has_pending():
                        return
                    continue
                for event, enqueued_ns in batch:
                    await self._deliver_async(event, enqueued_ns)
                if more:
                    await asyncio.sleep(0)
        finally:
            self.detach_loop()
            with self._lock:
                workers = list(self._observer_workers.values())
                for worker in workers:
                    self._stop_observer_locked(worker)
            # The owning supervisor applies its shutdown deadline and reports
            # a non-cooperative callback as unresolved. Never spawn replacements
            # while the old dispatcher is still joining these workers.
            for worker in workers:
                worker.thread.join()
            with self._lock:
                self._reap_observers_locked()

    def _has_pending(self) -> bool:
        with self._lock:
            return self._has_pending_locked()

    def snapshot(self) -> dict[str, Any]:
        """Return bounded queue-depth and saturation counters."""

        with self._lock:
            depths = {
                prio.name: (
                    self._p4_size_locked()
                    if prio is EventPriority.P4_TELEMETRY
                    else len(self._queues[prio])
                )
                for prio in self._capacities
            }
            return {
                "depths": depths,
                "capacities": {prio.name: cap for prio, cap in self._capacities.items()},
                "peak_depths": {prio.name: val for prio, val in self._peak_depth.items()},
                "saturated": {prio.name: val for prio, val in self._saturated.items()},
                "dropped_p4": self._dropped_p4,
                "coalesced_p4": self._coalesced_p4,
                "subscriber_count": len(self._subscribers),
                "safety_handler_count": len(self._p0_handlers),
                "subscriber_errors": self._subscriber_errors,
                "subscriber_overflows": self._subscriber_overflows,
                "notification_gap_count": (
                    sum(self._saturated.values()) + self._coalesced_p4 + self._subscriber_overflows
                ),
                "observer_workers": len(self._observer_workers),
                "p0_history_count": len(self._p0_history),
            }


__all__ = [
    "ActionEventPayload",
    "ControlRequestPayload",
    "EVENT_SCHEMA_VERSION",
    "EmptyPayload",
    "EventBus",
    "EventPayload",
    "EventPriority",
    "EventQueueFullError",
    "EventType",
    "ResourcePressurePayload",
    "RuntimeEvent",
    "ServiceEventPayload",
    "Subscription",
    "SystemStopPayload",
    "TaskLifecyclePayload",
    "TaskProgressPayload",
    "UserMessagePayload",
    "UserRequestPayload",
    "VerificationPayload",
    "make_event",
]
