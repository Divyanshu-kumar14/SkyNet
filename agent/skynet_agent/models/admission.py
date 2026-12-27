"""Bounded local model transport admission across independent asyncio loops."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from skynet_agent.models.base import ModelCancelledError, ModelUnavailableError


class RequestNotSent(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass(slots=True)
class _Request:
    operation: Callable[[], Coroutine[Any, Any, tuple[int, bytes]]]
    result: Future[tuple[int, bytes]]
    started: Future[None]
    foreground: bool


class ModelAdmission:
    """One transport operation at a time; cancellation cannot release active backend work.

    A cancelled caller returns immediately. Its admitted HTTP exchange continues
    to a full response (or a bounded transport error). If a request may have
    reached the backend, further admission fails closed after a transport error.
    """

    def __init__(self, capacity: int = 32) -> None:
        self._lock = threading.Lock()
        self._capacity = capacity
        self._pending: list[_Request] = []
        self._worker: threading.Thread | None = None
        self._active = False
        self._paused = False
        self._uncertain = False
        self._foreground_streak = 0

    async def run(
        self,
        operation: Callable[[], Coroutine[Any, Any, tuple[int, bytes]]],
        *,
        cancel: asyncio.Event | None,
        foreground: bool,
        on_wait: Callable[[], None] | None = None,
        on_start: Callable[[], None] | None = None,
    ) -> tuple[int, bytes]:
        if cancel is not None and cancel.is_set():
            raise ModelCancelledError("model request cancelled")
        request = _Request(operation, Future(), Future(), foreground)
        with self._lock:
            if self._paused:
                raise ModelCancelledError("model admission paused")
            if self._uncertain:
                raise ModelUnavailableError(
                    "backend termination unconfirmed; model admission fenced"
                )
            if len(self._pending) >= self._capacity:
                raise ModelUnavailableError("model admission queue full", code="service_busy")
            waited = self._active or bool(self._pending)
            self._pending.append(request)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="skynet-model", daemon=True)
                try:
                    self._worker.start()
                except BaseException:
                    self._worker = None
                    self._pending.remove(request)
                    raise
        result = asyncio.wrap_future(request.result)
        started = asyncio.wrap_future(request.started)
        cancel_waiter = asyncio.create_task(cancel.wait()) if cancel is not None else None
        try:
            if waited and on_wait is not None:
                on_wait()
            waiters: set[asyncio.Future[Any]] = {result}
            if cancel_waiter is not None:
                waiters.add(cancel_waiter)
            if waited and on_start is not None:
                await asyncio.wait(waiters | {started}, return_when=asyncio.FIRST_COMPLETED)
                if started.done() and (cancel is None or not cancel.is_set()):
                    on_start()
            if cancel_waiter is not None:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                if cancel is not None and cancel.is_set():
                    raise ModelCancelledError("model request cancelled")
            return await asyncio.shield(result)
        finally:
            with self._lock:
                if request in self._pending:
                    self._pending.remove(request)
                    request.result.cancel()

            # The cross-loop future is private to this caller. Discarding it
            # never cancels a running backend exchange.
            def consume(done: asyncio.Future[tuple[int, bytes]]) -> None:
                if not done.cancelled():
                    done.exception()

            result.add_done_callback(consume)
            if cancel_waiter is not None:
                cancel_waiter.cancel()
                await asyncio.gather(cancel_waiter, return_exceptions=True)

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._worker = None
                    return
                # Prefer up to three foreground jobs before the oldest proposal.
                foreground = self._foreground_streak < 3
                index = next(
                    (i for i, item in enumerate(self._pending) if item.foreground == foreground), 0
                )
                request = self._pending.pop(index)
                self._foreground_streak = (
                    min(3, self._foreground_streak + 1) if request.foreground else 0
                )
                self._active = True
                request.result.set_running_or_notify_cancel()
                request.started.set_result(None)
            try:
                response = asyncio.run(request.operation())
            except RequestNotSent as exc:
                request.result.set_exception(exc.error)
            except BaseException as exc:
                with self._lock:
                    self._uncertain = True
                    pending, self._pending = self._pending, []
                request.result.set_exception(exc)
                for item in pending:
                    item.result.set_exception(
                        ModelUnavailableError("backend termination unconfirmed")
                    )
            else:
                request.result.set_result(response)
            finally:
                with self._lock:
                    self._active = False

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            pending, self._pending = self._pending, []
        for item in pending:
            item.result.set_exception(ModelCancelledError("model admission paused"))

    def resume(self) -> None:
        with self._lock:
            self._paused = False

    def wait(self, timeout: float) -> bool:
        with self._lock:
            worker = self._worker
        if worker is not None:
            worker.join(timeout)
        return worker is None or not worker.is_alive()

    def busy(self) -> bool:
        """Advisory pressure signal for optional background work."""
        with self._lock:
            return self._active or bool(self._pending) or self._paused or self._uncertain

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": int(self._active),
                "worker_alive": self._worker is not None and self._worker.is_alive(),
                "queued": len(self._pending),
                "capacity": self._capacity,
                "paused": self._paused,
                "backend_termination_unconfirmed": self._uncertain or self._active,
            }
