"""Deterministic admission, cancellation and backend-drain regressions."""

from __future__ import annotations

import asyncio
import threading

import pytest

from skynet_agent.models.admission import ModelAdmission, RequestNotSent
from skynet_agent.models.base import ModelCancelledError, ModelUnavailableError


@pytest.mark.asyncio
async def test_cancelled_waiter_reclaims_capacity_and_active_drains() -> None:
    gate = ModelAdmission(capacity=1)
    assert not gate.busy()
    entered, release = threading.Event(), threading.Event()
    active_cancel, waiter_cancel = asyncio.Event(), asyncio.Event()

    async def hold() -> tuple[int, bytes]:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.001)
        return 200, b"done"

    async def followup() -> tuple[int, bytes]:
        return 200, b"next"

    first = asyncio.create_task(gate.run(hold, cancel=active_cancel, foreground=True))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        queued = asyncio.Event()
        waiter = asyncio.create_task(
            gate.run(
                followup,
                cancel=waiter_cancel,
                foreground=False,
                on_wait=queued.set,
            )
        )
        await asyncio.wait_for(queued.wait(), 2)
        with pytest.raises(ModelUnavailableError, match="queue full"):
            await gate.run(followup, cancel=None, foreground=True)
        waiter_cancel.set()
        with pytest.raises(ModelCancelledError):
            await waiter
        assert gate.snapshot()["queued"] == 0
        active_cancel.set()
        with pytest.raises(ModelCancelledError):
            await first
        assert gate.snapshot()["active"] == 1
        assert gate.busy()
        assert gate.snapshot()["backend_termination_unconfirmed"]
        replacement_queued = asyncio.Event()
        replacement = asyncio.create_task(
            gate.run(
                followup,
                cancel=None,
                foreground=True,
                on_wait=replacement_queued.set,
            )
        )
        await asyncio.wait_for(replacement_queued.wait(), 2)
        assert not replacement.done()
        release.set()
        assert await asyncio.wait_for(replacement, 2) == (200, b"next")
        assert await asyncio.to_thread(gate.wait, 2)
        assert not gate.snapshot()["backend_termination_unconfirmed"]
        assert not gate.busy()
    finally:
        release.set()
        gate.pause()
        assert await asyncio.to_thread(gate.wait, 2)


@pytest.mark.asyncio
async def test_foreground_preference_has_bounded_burst() -> None:
    gate = ModelAdmission(capacity=8)
    entered, release = threading.Event(), threading.Event()
    order: list[str] = []

    async def hold() -> tuple[int, bytes]:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.001)
        return 200, b""

    async def run(name: str) -> tuple[int, bytes]:
        order.append(name)
        return 200, b""

    first = asyncio.create_task(gate.run(hold, cancel=None, foreground=False))
    tasks = [first]
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        for name, foreground in [("background", False), *((f"fg{i}", True) for i in range(4))]:
            queued = asyncio.Event()
            tasks.append(
                asyncio.create_task(
                    gate.run(
                        lambda name=name: run(name),
                        cancel=None,
                        foreground=foreground,
                        on_wait=queued.set,
                    )
                )
            )
            await asyncio.wait_for(queued.wait(), 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert order == ["fg0", "fg1", "fg2", "background", "fg3"]
    finally:
        release.set()
        gate.pause()
        assert await asyncio.to_thread(gate.wait, 2)


@pytest.mark.asyncio
async def test_pre_send_failure_keeps_admission_open() -> None:
    gate = ModelAdmission()

    async def fail() -> tuple[int, bytes]:
        raise RequestNotSent(ConnectionRefusedError("server starting"))

    async def recover() -> tuple[int, bytes]:
        return 200, b"ok"

    with pytest.raises(ConnectionRefusedError, match="server starting"):
        await gate.run(fail, cancel=None, foreground=True)
    assert await gate.run(recover, cancel=None, foreground=True) == (200, b"ok")
    assert await asyncio.to_thread(gate.wait, 2)
    assert not gate.snapshot()["backend_termination_unconfirmed"]


@pytest.mark.asyncio
async def test_transport_failure_fences_later_backend_admission() -> None:
    gate = ModelAdmission()

    async def fail() -> tuple[int, bytes]:
        raise TimeoutError("uncertain backend completion")

    with pytest.raises(TimeoutError):
        await gate.run(fail, cancel=None, foreground=True)
    assert await asyncio.to_thread(gate.wait, 2)
    assert gate.snapshot()["backend_termination_unconfirmed"]
    gate.resume()
    with pytest.raises(ModelUnavailableError, match="termination unconfirmed"):
        await gate.run(fail, cancel=None, foreground=True)
