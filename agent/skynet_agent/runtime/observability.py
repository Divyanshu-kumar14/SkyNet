"""Bounded in-memory runtime observability reusing `eval.metrics.percentile_summary`."""

from __future__ import annotations

import threading
from collections import deque
from typing import Any

from skynet_agent.eval.metrics import percentile_summary


def _summary_or_none(samples: deque[float]) -> dict[str, int | float] | None:
    if not samples:
        return None
    return {**percentile_summary(list(samples)), "max": max(samples)}


class RuntimeMetrics:
    """Thread-safe bounded metric windows (no prompts, frames, audio, or secrets)."""

    def __init__(self, *, window_size: int = 512) -> None:
        if type(window_size) is not int or window_size <= 0:
            raise ValueError("window_size must be a positive int")
        self._lock = threading.Lock()
        self._enqueue_ms: deque[float] = deque(maxlen=window_size)
        self._dispatch_ms: deque[float] = deque(maxlen=window_size)
        self._control_ack_ms: deque[float] = deque(maxlen=window_size)
        self._cancel_ack_ms: deque[float] = deque(maxlen=window_size)
        self._cancel_complete_ms: deque[float] = deque(maxlen=window_size)
        self._queue_wait_ms: deque[float] = deque(maxlen=window_size)
        self._task_exec_ms: deque[float] = deque(maxlen=window_size)
        self._loop_lag_ms: deque[float] = deque(maxlen=window_size)
        self._service_failures = 0
        self._shutdown_ms: float | None = None

    def record_enqueue(self, latency_ms: float) -> None:
        with self._lock:
            self._enqueue_ms.append(max(0.0, float(latency_ms)))

    def record_dispatch(self, latency_ms: float) -> None:
        with self._lock:
            self._dispatch_ms.append(max(0.0, float(latency_ms)))

    def record_control_ack(self, latency_ms: float) -> None:
        with self._lock:
            self._control_ack_ms.append(max(0.0, float(latency_ms)))

    def record_cancel_ack(self, latency_ms: float) -> None:
        with self._lock:
            self._cancel_ack_ms.append(max(0.0, float(latency_ms)))

    def record_cancel_complete(self, latency_ms: float) -> None:
        with self._lock:
            self._cancel_complete_ms.append(max(0.0, float(latency_ms)))

    def record_queue_wait(self, latency_ms: float) -> None:
        with self._lock:
            self._queue_wait_ms.append(max(0.0, float(latency_ms)))

    def record_task_exec(self, latency_ms: float) -> None:
        with self._lock:
            self._task_exec_ms.append(max(0.0, float(latency_ms)))

    def record_loop_lag(self, latency_ms: float) -> None:
        with self._lock:
            self._loop_lag_ms.append(max(0.0, float(latency_ms)))

    def record_service_failure(self) -> None:
        with self._lock:
            self._service_failures += 1

    def record_shutdown(self, duration_ms: float) -> None:
        with self._lock:
            self._shutdown_ms = round(max(0.0, float(duration_ms)), 3)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enqueue_ms": _summary_or_none(self._enqueue_ms),
                "dispatch_ms": _summary_or_none(self._dispatch_ms),
                "control_ack_ms": _summary_or_none(self._control_ack_ms),
                "cancel_ack_ms": _summary_or_none(self._cancel_ack_ms),
                "cancel_complete_ms": _summary_or_none(self._cancel_complete_ms),
                "queue_wait_ms": _summary_or_none(self._queue_wait_ms),
                "task_exec_ms": _summary_or_none(self._task_exec_ms),
                "loop_lag_ms": _summary_or_none(self._loop_lag_ms),
                "service_failures": self._service_failures,
                "shutdown_ms": self._shutdown_ms,
            }


__all__ = ["RuntimeMetrics"]
