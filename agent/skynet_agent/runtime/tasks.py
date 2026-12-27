"""Authoritative task lifecycle state machine, cancellation tokens, and desktop ownership."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from skynet_agent.intents import TASK_ID_PREFIX_PATTERN
from skynet_agent.runtime.plans import TaskPlan


class ExecutionClass(StrEnum):
    FOREGROUND_CONTROL = "foreground_control"
    BACKGROUND_READ_ONLY = "background_read_only"
    DESKTOP_MUTATION = "desktop_mutation"
    MODEL_INFERENCE = "model_inference"
    SAFETY_CONTROL = "safety_control"


class TaskResource(StrEnum):
    DESKTOP = "desktop"
    BACKGROUND_WORKER = "background_worker"
    MODEL_INFERENCE = "model_inference"


TASK_RESOURCES = {
    ExecutionClass.DESKTOP_MUTATION: TaskResource.DESKTOP,
    ExecutionClass.BACKGROUND_READ_ONLY: TaskResource.BACKGROUND_WORKER,
    ExecutionClass.MODEL_INFERENCE: TaskResource.MODEL_INFERENCE,
}

MAX_TASK_RESULT_BYTES = 4096


class TaskState(StrEnum):
    """Task lifecycle states, including plans paused at a step boundary."""

    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"


TERMINAL_TASK_STATES = frozenset({TaskState.CANCELLED, TaskState.COMPLETED, TaskState.FAILED})

_ALLOWED_TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.CREATED: frozenset(
        {
            TaskState.QUEUED,
            TaskState.RUNNING,
            TaskState.CANCELLING,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.QUEUED: frozenset(
        {TaskState.RUNNING, TaskState.PAUSED, TaskState.CANCELLED, TaskState.FAILED}
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.PAUSED,
            TaskState.CANCELLING,
            TaskState.CANCELLED,
            TaskState.COMPLETED,
            TaskState.FAILED,
        }
    ),
    TaskState.PAUSED: frozenset({TaskState.QUEUED, TaskState.CANCELLED, TaskState.FAILED}),
    # If an external action already committed cleanly right before cancellation
    # was observed, allow COMPLETED with cancel_outcome="already_completed"
    # rather than falsely claiming rollback. Terminal states stay immutable.
    TaskState.CANCELLING: frozenset({TaskState.CANCELLED, TaskState.COMPLETED, TaskState.FAILED}),
    TaskState.CANCELLED: frozenset(),
    TaskState.COMPLETED: frozenset(),
    TaskState.FAILED: frozenset(),
}


class IllegalTaskTransitionError(RuntimeError):
    """Raised on an invalid or post-terminal task state transition."""


class TaskQueueFullError(RuntimeError):
    """Raised when non-terminal task capacity is exhausted."""


class CancellationToken:
    """Thread-safe per-task cancellation token with zero-poll asyncio hooks."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._requested_ns: int | None = None
        self._async_hooks: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    @property
    def thread_event(self) -> threading.Event:
        """Return the underlying ``threading.Event`` for synchronous wait gates."""

        return self._event

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @property
    def requested_ns(self) -> int | None:
        with self._lock:
            return self._requested_ns

    def register_async_event(
        self, loop: asyncio.AbstractEventLoop, event: asyncio.Event
    ) -> Callable[[], None]:
        """Register an ``asyncio.Event`` woken immediately via ``call_soon_threadsafe``."""

        entry = (loop, event)
        already = False
        with self._lock:
            if self._event.is_set():
                already = True
            else:
                self._async_hooks.add(entry)
        if already:
            _wake_async_event(loop, event)

        def unregister() -> None:
            with self._lock:
                self._async_hooks.discard(entry)

        return unregister

    def cancel(self, reason: str = "user_cancel") -> bool:
        """Trip cancellation idempotently; returns ``True`` only on the first call."""

        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._requested_ns = time.monotonic_ns()
            self._event.set()
            hooks = list(self._async_hooks)
            self._async_hooks.clear()
        for loop, event in hooks:
            _wake_async_event(loop, event)
        return True


def _wake_async_event(loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        event.set()
    else:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass


@dataclass(frozen=True, slots=True)
class CancelAck:
    """Acknowledgement returned immediately upon requesting cancellation."""

    task_id: str
    state: TaskState
    ack_ms: float
    newly_requested: bool
    already_terminal: bool
    in_flight_at_cancel: bool
    action_fence_confirmed: bool | None = None


@dataclass(slots=True)
class TaskRecord:
    """Mutable internal task record owned exclusively by ``TaskRegistry``."""

    task_id: str
    correlation_id: str
    generation: int
    source: str
    state: TaskState
    token: CancellationToken
    created_ns: int
    execution_class: ExecutionClass = ExecutionClass.DESKTOP_MUTATION
    high_priority: bool = False
    waiting_for: TaskResource | None = None
    result_json: str | None = None
    queued_ns: int | None = None
    started_ns: int | None = None
    first_started_ns: int | None = None
    cancel_requested_ns: int | None = None
    cancel_acknowledged_ns: int | None = None
    quiesced_ns: int | None = None
    completed_ns: int | None = None
    phase: str = "created"
    pause_requested: bool = False
    revision: int = 1
    ok: bool | None = None
    error_code: str | None = None
    cancel_reason: str | None = None
    cancel_outcome: str | None = None
    in_flight_at_cancel: bool = False
    action_fence_confirmed: bool | None = None
    executed_actions: int = 0
    model_calls: int = 0
    route_kind: str | None = None
    title: str | None = None
    result_summary: str | None = None
    plan: TaskPlan | None = None

    def snapshot(self) -> dict[str, Any]:
        """Return a sanitized dict view containing no instruction/screen/secret data."""

        queue_wait_ms = (
            round((self.started_ns - self.queued_ns) / 1_000_000.0, 3)
            if self.started_ns is not None and self.queued_ns is not None
            else None
        )
        run_ms = (
            round((self.completed_ns - self.first_started_ns) / 1_000_000.0, 3)
            if self.completed_ns is not None and self.first_started_ns is not None
            else None
        )
        cancel_ack_ms = (
            round((self.cancel_acknowledged_ns - self.cancel_requested_ns) / 1_000_000.0, 3)
            if self.cancel_acknowledged_ns is not None and self.cancel_requested_ns is not None
            else None
        )
        cancel_complete_ms = (
            round((self.quiesced_ns - self.cancel_requested_ns) / 1_000_000.0, 3)
            if self.quiesced_ns is not None and self.cancel_requested_ns is not None
            else None
        )
        resources = [TASK_RESOURCES[self.execution_class].value]
        if self.waiting_for is not None and self.waiting_for.value not in resources:
            resources.append(self.waiting_for.value)
        return {
            "task_id": self.task_id,
            "correlation_id": self.correlation_id,
            "generation": self.generation,
            "source": self.source,
            "state": self.state.value,
            "phase": self.phase,
            "pause_requested": self.pause_requested,
            "execution_class": self.execution_class.value,
            "required_resources": resources,
            "waiting_for": self.waiting_for,
            "priority": "high" if self.high_priority else "normal",
            "result_available": self.result_json is not None,
            "revision": self.revision,
            "ok": self.ok,
            "error_code": self.error_code,
            "cancel_reason": self.cancel_reason,
            "cancel_outcome": self.cancel_outcome,
            "in_flight_at_cancel": self.in_flight_at_cancel,
            "action_fence_confirmed": self.action_fence_confirmed,
            "executed_actions": self.executed_actions,
            "model_calls": self.model_calls,
            "route_kind": self.route_kind,
            "title": self.title,
            "result_summary": self.result_summary,
            "queue_wait_ms": queue_wait_ms,
            "execution_ms": run_ms,
            "cancel_ack_ms": cancel_ack_ms,
            "cancel_complete_ms": cancel_complete_ms,
        }


class TaskRegistry:
    """Single authoritative thread-safe owner of task lifecycle state.

    Enforces bounded retention by evicting the oldest terminal records first;
    non-terminal tasks are never evicted.
    """

    def __init__(
        self,
        *,
        max_retained_tasks: int = 256,
        max_non_terminal_tasks: int = 32,
    ) -> None:
        if type(max_retained_tasks) is not int or max_retained_tasks <= 0:
            raise ValueError("max_retained_tasks must be a positive int")
        if type(max_non_terminal_tasks) is not int or max_non_terminal_tasks <= 0:
            raise ValueError("max_non_terminal_tasks must be a positive int")
        self._lock = threading.Lock()
        self._max_retained = max_retained_tasks
        self._max_non_terminal = max_non_terminal_tasks
        self._records: OrderedDict[str, TaskRecord] = OrderedDict()
        self._next_generation = 1
        self._evicted_count = 0

    def create(
        self,
        *,
        correlation_id: str,
        source: str,
        task_id: str | None = None,
        execution_class: ExecutionClass = ExecutionClass.DESKTOP_MUTATION,
        high_priority: bool = False,
        plan: TaskPlan | None = None,
    ) -> tuple[TaskRecord, CancellationToken]:
        """Create a new task in ``CREATED`` state with a unique monotonic generation."""

        now_ns = time.monotonic_ns()
        tid = task_id or uuid.uuid4().hex
        token = CancellationToken()
        with self._lock:
            if tid in self._records:
                raise ValueError(f"duplicate task_id {tid!r}")
            non_terminal = sum(
                1 for rec in self._records.values() if rec.state not in TERMINAL_TASK_STATES
            )
            if non_terminal >= self._max_non_terminal:
                raise TaskQueueFullError(
                    f"non-terminal task limit reached ({self._max_non_terminal})"
                )
            gen = self._next_generation
            self._next_generation += 1
            record = TaskRecord(
                task_id=tid,
                correlation_id=correlation_id[:128],
                generation=gen,
                source=source,
                state=TaskState.CREATED,
                token=token,
                created_ns=now_ns,
                execution_class=execution_class,
                high_priority=high_priority,
                plan=plan,
            )
            self._records[tid] = record
            self._evict_locked()
            return record, token

    def _evict_locked(self) -> None:
        while len(self._records) > self._max_retained:
            evict_id = next(
                (tid for tid, rec in self._records.items() if rec.state in TERMINAL_TASK_STATES),
                None,
            )
            if evict_id is None:
                return
            del self._records[evict_id]
            self._evicted_count += 1

    def _transition_locked(self, record: TaskRecord, target: TaskState) -> TaskState:
        previous = record.state
        if target not in _ALLOWED_TASK_TRANSITIONS[previous]:
            raise IllegalTaskTransitionError(
                f"illegal task transition {previous.value} -> {target.value} for {record.task_id}"
            )
        record.state = target
        record.waiting_for = None
        record.pause_requested = False
        record.revision += 1
        return previous

    def get_plan(self, task_id: str) -> TaskPlan | None:
        with self._lock:
            record = self._records.get(task_id)
            return record.plan if record is not None else None

    def refresh_generation(self, task_id: str) -> int:
        with self._lock:
            record = self._records[task_id]
            record.generation = self._next_generation
            self._next_generation += 1
            record.revision += 1
            return record.generation

    def request_plan_pause(self, task_id: str) -> TaskState:
        with self._lock:
            record = self._records[task_id]
            if record.state is TaskState.QUEUED:
                self._transition_locked(record, TaskState.PAUSED)
                record.phase = "paused"
            elif record.state is TaskState.RUNNING:
                record.pause_requested = True
                record.revision += 1
            else:
                raise IllegalTaskTransitionError("only queued or running plans can pause")
            return record.state

    def requeue_plan(self, task_id: str) -> CancellationToken:
        with self._lock:
            record = self._records[task_id]
            if record.state is not TaskState.RUNNING:
                raise IllegalTaskTransitionError("only running plans can requeue")
            if record.pause_requested:
                self._transition_locked(record, TaskState.PAUSED)
                record.phase = "paused"
            else:
                record.state = TaskState.QUEUED
                record.phase = "queued"
                record.waiting_for = TASK_RESOURCES[record.execution_class]
                record.queued_ns = time.monotonic_ns()
                record.revision += 1
            record.token = CancellationToken()
            record.action_fence_confirmed = None
            return record.token

    def set_priority(self, task_id: str, high: bool) -> None:
        with self._lock:
            record = self._records[task_id]
            record.high_priority = high
            record.revision += 1

    def mark_queued(self, task_id: str) -> dict[str, Any]:
        now_ns = time.monotonic_ns()
        with self._lock:
            record = self._records[task_id]
            prev = self._transition_locked(record, TaskState.QUEUED)
            record.queued_ns = now_ns
            record.phase = "queued"
            record.waiting_for = TASK_RESOURCES[record.execution_class]
            return {"previous": prev.value, **record.snapshot()}

    def mark_running(self, task_id: str) -> dict[str, Any] | None:
        """Transition ``CREATED``/``QUEUED`` -> ``RUNNING`` unless already cancelled."""

        now_ns = time.monotonic_ns()
        with self._lock:
            record = self._records.get(task_id)
            if (
                record is None
                or record.state in TERMINAL_TASK_STATES
                or record.state is TaskState.CANCELLING
            ):
                return None
            prev = self._transition_locked(record, TaskState.RUNNING)
            record.started_ns = now_ns
            if record.first_started_ns is None:
                record.first_started_ns = now_ns
            record.phase = "running"
            return {"previous": prev.value, **record.snapshot()}

    def update_phase(self, task_id: str, phase: str) -> dict[str, Any] | None:
        phase = phase[:96]
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.state is not TaskState.RUNNING or record.phase == phase:
                return None
            record.phase = phase
            record.waiting_for = (
                TaskResource.MODEL_INFERENCE if phase == "waiting_for_resources" else None
            )
            record.revision += 1
            return record.snapshot()

    def request_cancel(
        self, task_id: str, *, reason: str = "user_cancel"
    ) -> tuple[CancelAck, dict[str, Any]] | None:
        """Idempotently request cancellation and distinguish queued vs in-flight work."""

        started_ns = time.monotonic_ns()
        token_to_cancel: CancellationToken | None = None
        newly_requested = False
        already_terminal = False
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            prev = record.state
            if prev in TERMINAL_TASK_STATES:
                already_terminal = True
            elif prev is TaskState.CANCELLING:
                pass
            elif prev in {TaskState.CREATED, TaskState.QUEUED, TaskState.PAUSED}:
                newly_requested = True
                record.cancel_requested_ns = started_ns
                record.cancel_reason = reason
                record.cancel_outcome = (
                    "cancelled_while_paused"
                    if prev is TaskState.PAUSED
                    else "cancelled_before_start"
                )
                self._transition_locked(record, TaskState.CANCELLED)
                record.phase = "cancelled"
                record.ok = False
                record.error_code = reason
                record.quiesced_ns = time.monotonic_ns()
                record.completed_ns = record.quiesced_ns
                record.cancel_acknowledged_ns = record.quiesced_ns
                token_to_cancel = record.token
                self._evict_locked()
            else:
                # RUNNING: mark CANCELLING; worker completion transitions to CANCELLED
                # (or COMPLETED with cancel_outcome="already_completed").
                newly_requested = True
                record.cancel_requested_ns = started_ns
                record.cancel_reason = reason
                record.in_flight_at_cancel = True
                self._transition_locked(record, TaskState.CANCELLING)
                record.phase = "cancelling"
                record.cancel_acknowledged_ns = time.monotonic_ns()
                token_to_cancel = record.token
            if token_to_cancel is not None:
                token_to_cancel.cancel(reason)
            ack = CancelAck(
                task_id=record.task_id,
                state=record.state,
                ack_ms=round((time.monotonic_ns() - started_ns) / 1_000_000.0, 3),
                newly_requested=newly_requested,
                already_terminal=already_terminal,
                in_flight_at_cancel=record.in_flight_at_cancel,
                action_fence_confirmed=record.action_fence_confirmed,
            )
            snap = {"previous": prev.value, **record.snapshot()}
        return ack, snap

    def record_action_fence(self, task_id: str, confirmed: bool) -> None:
        with self._lock:
            record = self._records.get(task_id)
            if (
                record is not None
                and record.state not in TERMINAL_TASK_STATES
                and record.action_fence_confirmed is not True
                and record.action_fence_confirmed != confirmed
            ):
                record.action_fence_confirmed = confirmed
                record.revision += 1

    def cancel_all(
        self, *, reason: str = "emergency_stop"
    ) -> list[tuple[CancelAck, dict[str, Any]]]:
        """Cancel every non-terminal task immediately."""

        with self._lock:
            candidates = [
                tid for tid, rec in self._records.items() if rec.state not in TERMINAL_TASK_STATES
            ]
        results: list[tuple[CancelAck, dict[str, Any]]] = []
        for tid in candidates:
            outcome = self.request_cancel(tid, reason=reason)
            if outcome is not None:
                results.append(outcome)
        return results

    def finish(
        self,
        task_id: str,
        *,
        ok: bool,
        error_code: str | None = None,
        executed_actions: int = 0,
        model_calls: int = 0,
        route_kind: str | None = None,
        cancelled: bool = False,
        result_json: str | None = None,
    ) -> dict[str, Any]:
        """Atomically finalize a task once execution has quiesced."""

        now_ns = time.monotonic_ns()
        with self._lock:
            record = self._records[task_id]
            prev = record.state
            if prev in TERMINAL_TASK_STATES:
                return {"previous": prev.value, "ignored": True, **record.snapshot()}
            record.quiesced_ns = now_ns
            record.completed_ns = now_ns
            record.executed_actions = executed_actions
            record.model_calls = model_calls
            record.route_kind = route_kind
            if prev is TaskState.CANCELLING:
                if ok and not cancelled:
                    record.cancel_outcome = "already_completed"
                    record.ok = True
                    record.error_code = None
                    record.phase = "completed"
                    self._transition_locked(record, TaskState.COMPLETED)
                else:
                    record.cancel_outcome = "cancelled_after_ack"
                    record.ok = False
                    record.error_code = error_code or record.cancel_reason or "task_cancelled"
                    record.phase = "cancelled"
                    self._transition_locked(record, TaskState.CANCELLED)
            elif cancelled:
                record.cancel_outcome = "cancelled_after_ack"
                record.ok = False
                record.error_code = error_code or "task_cancelled"
                record.phase = "cancelled"
                self._transition_locked(record, TaskState.CANCELLED)
            elif ok:
                record.ok = True
                record.error_code = None
                record.phase = "completed"
                self._transition_locked(record, TaskState.COMPLETED)
            else:
                record.ok = False
                record.error_code = error_code or "task_failed"
                record.phase = "failed"
                self._transition_locked(record, TaskState.FAILED)
            if record.ok and result_json is not None and len(result_json) <= MAX_TASK_RESULT_BYTES:
                record.result_json = result_json
            self._evict_locked()
            return {"previous": prev.value, "ignored": False, **record.snapshot()}

    def get(self, task_id: str, *, include_result: bool = False) -> dict[str, Any] | None:
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                return None
            snapshot = record.snapshot()
            if include_result and record.result_json is not None:
                snapshot["result"] = json.loads(record.result_json)
            return snapshot

    def resolve_task_id(self, prefix: str) -> str:
        """Resolve a hexadecimal prefix across all retained task records."""
        prefix = prefix.casefold()
        if not re.fullmatch(TASK_ID_PREFIX_PATTERN, prefix):
            raise ValueError("Task ID must contain 8–32 hexadecimal characters.")
        with self._lock:
            matches = [task_id for task_id in self._records if task_id.startswith(prefix)]
        if not matches:
            raise ValueError(f"No task matches ID prefix {prefix}.")
        if len(matches) > 1:
            raise ValueError(f"Multiple tasks match ID prefix {prefix}. Specify a longer ID.")
        return matches[0]

    def list_tasks(
        self, *, limit: int = 50, before_generation: int | None = None
    ) -> list[dict[str, Any]]:
        capped = max(1, min(limit, self._max_retained))
        with self._lock:
            items = [
                rec
                for rec in sorted(
                    self._records.values(), key=lambda rec: rec.generation, reverse=True
                )
                if before_generation is None or rec.generation < before_generation
            ]
            return [rec.snapshot() for rec in items[:capped]]

    def desktop_snapshot(self, *, desktop_only: bool = False) -> list[dict[str, Any]]:
        """Retain every live task and the eight most recent terminal tasks on the panel."""
        with self._lock:
            active: list[dict[str, Any]] = []
            recent: list[dict[str, Any]] = []
            for record in reversed(self._records.values()):
                if desktop_only and record.execution_class is not ExecutionClass.DESKTOP_MUTATION:
                    continue
                if record.state not in TERMINAL_TASK_STATES:
                    snapshot = record.snapshot()
                    if (
                        record.plan is not None
                        and record.plan.pending is None
                        and not record.pause_requested
                    ):
                        snapshot["plan_revision"] = record.plan.revision
                    active.append(snapshot)
                elif len(recent) < 8:
                    recent.append(record.snapshot())
            return active + recent

    def counts(self) -> dict[str, int]:
        with self._lock:
            active = sum(
                1
                for rec in self._records.values()
                if rec.state in {TaskState.RUNNING, TaskState.CANCELLING}
            )
            queued = sum(1 for rec in self._records.values() if rec.state is TaskState.QUEUED)
            return {
                "active": active,
                "queued": queued,
                "retained": len(self._records),
                "max_retained": self._max_retained,
                "evicted": self._evicted_count,
            }


@dataclass(frozen=True, slots=True)
class DesktopLease:
    """Monotonic, non-reusable ownership token for desktop mutations."""

    task_id: str
    generation: int


class DesktopOwnership:
    """Single in-process owner guarding agent-side desktop mutation submission.

    Complements (never replaces) ``skynetd``'s authoritative execution lock and
    policy gate. Does not claim exclusive control over the physical user's input.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._holder: DesktopLease | None = None
        self._revoked_generations: int = 0
        self._contentions: int = 0
        self._acquisitions: int = 0

    def try_acquire(
        self, task_id: str, generation: int, *, token: CancellationToken | None = None
    ) -> DesktopLease | None:
        with self._cond:
            if token is not None and token.is_cancelled:
                return None
            if self._holder is not None:
                self._contentions += 1
                return None
            if generation <= self._revoked_generations:
                return None
            lease = DesktopLease(task_id=task_id, generation=generation)
            self._holder = lease
            self._acquisitions += 1
            return lease

    def acquire(
        self,
        task_id: str,
        generation: int,
        *,
        token: CancellationToken | None = None,
        timeout: float | None = None,
    ) -> DesktopLease | None:
        """Acquire ownership, waking promptly if cancelled or timed out."""

        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._holder is not None:
                if token is not None and token.is_cancelled:
                    return None
                if generation <= self._revoked_generations:
                    return None
                self._contentions += 1
                wait_s = 0.02
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    wait_s = min(wait_s, remaining)
                self._cond.wait(timeout=wait_s)
            if token is not None and token.is_cancelled:
                return None
            if generation <= self._revoked_generations:
                return None
            lease = DesktopLease(task_id=task_id, generation=generation)
            self._holder = lease
            self._acquisitions += 1
            return lease

    def release(self, lease: DesktopLease) -> bool:
        with self._cond:
            if self._holder != lease:
                return False
            self._holder = None
            if lease.generation > self._revoked_generations:
                self._revoked_generations = lease.generation
            self._cond.notify_all()
            return True

    def is_held_by(self, task_id: str, generation: int) -> bool:
        with self._cond:
            return (
                self._holder is not None
                and self._holder.task_id == task_id
                and self._holder.generation == generation
            )

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            holder = self._holder
            return {
                "held": holder is not None,
                "holder_task_id": holder.task_id if holder is not None else None,
                "holder_generation": holder.generation if holder is not None else None,
                "acquisitions": self._acquisitions,
                "contentions": self._contentions,
                "revoked_high_water": self._revoked_generations,
            }


__all__ = [
    "CancelAck",
    "CancellationToken",
    "DesktopLease",
    "DesktopOwnership",
    "IllegalTaskTransitionError",
    "TERMINAL_TASK_STATES",
    "TaskQueueFullError",
    "TaskRecord",
    "TaskRegistry",
    "TaskState",
]
