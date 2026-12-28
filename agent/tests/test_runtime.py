"""Unit, concurrency, integration, and security tests for SkyNet Phase 2.1 runtime."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.decide import (
    ModelDecisionCancelled,
    PreparedRequest,
    await_model_plan_cancellable,
)
from skynet_agent.runtime import (
    AgentSupervisor,
    ControlRequestPayload,
    DesktopOwnership,
    EmptyPayload,
    EventBus,
    EventPriority,
    EventQueueFullError,
    EventType,
    IllegalTaskTransitionError,
    ResourcePressurePayload,
    RuntimeEvent,
    ServiceEventPayload,
    SystemStopPayload,
    TaskExecutionContext,
    TaskOutcome,
    TaskQueueFullError,
    TaskRegistry,
    TaskState,
    UserRequestPayload,
    make_event,
)
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.session import AgentSession, SocketDaemonPeer


def _make_sample_context(title: str = "Docs", seq: int = 1) -> dict[str, Any]:
    return {
        "active": {"address": "0x1", "title": title, "class": "firefox", "workspace": {"id": 1}},
        "clients": [
            {
                "address": "0x1",
                "title": title,
                "class": "firefox",
                "workspace": {"id": 1},
                "pid": 1234,
                "hidden": False,
            }
        ],
        "monitors": [{"name": "HEADLESS-1", "focused": True, "width": 1920, "height": 1080}],
        "observation": {
            "seq": seq,
            "target": {"kind": "window", "address": "0x1", "observation_seq": seq},
        },
    }


class _FakeDaemon:
    def __init__(self, *, propose_delay: float = 0.0, deny: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.propose_entered = threading.Event()
        self.release_propose = threading.Event()
        self.release_propose.set()
        self.propose_delay = propose_delay
        self.deny = deny

    def get_context(self) -> dict[str, Any]:
        return _make_sample_context()

    def propose(self, action: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.calls.append(action)
        self.propose_entered.set()
        self.release_propose.wait(timeout=5.0)
        if self.propose_delay > 0:
            time.sleep(self.propose_delay)
        if self.deny:
            return {
                "id": "d-1",
                "ok": False,
                "error": {"code": "policy_denied", "message": "target_not_allowed"},
            }
        return {
            "id": "d-1",
            "ok": True,
            "result": {"decision": "allow", "executed": True},
        }


# ---------------------------------------------------------------------------
# Unit tests: Events, queues, backpressure, subscriptions
# ---------------------------------------------------------------------------


def test_event_validation_and_immutability() -> None:
    ev = make_event(
        EventType.USER_REQUEST_RECEIVED,
        source="ipc",
        correlation_id="req-1",
        payload=UserRequestPayload(
            task_id="t1", instruction_chars=12, has_expects=False, max_steps=12, max_seconds=60
        ),
        task_id="t1",
    )
    assert ev.priority is EventPriority.P2_USER
    assert ev.schema_version == 1
    with pytest.raises(dataclasses.FrozenInstanceError):
        ev.source = "other"  # type: ignore[misc]

    # Unrestricted dict payloads are rejected.
    with pytest.raises(TypeError, match="unsupported payload type"):
        RuntimeEvent(
            event_id="e1",
            event_type=EventType.USER_REQUEST_RECEIVED,
            priority=EventPriority.P2_USER,
            source="ipc",
            correlation_id="req-1",
            payload={"raw_secret": "nope"},  # type: ignore[arg-type]
        )

    # Only safety events may use P0_SAFETY, and safety events must use P0_SAFETY.
    with pytest.raises(ValueError, match="only safety event types"):
        make_event(
            EventType.USER_REQUEST_RECEIVED,
            source="ipc",
            correlation_id="c",
            payload=EmptyPayload(),
            priority=EventPriority.P0_SAFETY,
        )
    with pytest.raises(ValueError, match="must use EventPriority.P0_SAFETY"):
        make_event(
            EventType.EMERGENCY_STOP_REQUESTED,
            source="cli",
            correlation_id="c",
            payload=SystemStopPayload(source="cli"),
            priority=EventPriority.P1_CONTROL,
        )
    # Coalescing is restricted to lossy P4 telemetry.
    with pytest.raises(ValueError, match="coalesce_key"):
        make_event(
            EventType.TASK_QUEUED,
            source="sup",
            correlation_id="c",
            payload=EmptyPayload(),
            coalesce_key="frame",
        )


def test_event_bus_priority_anti_starvation_and_overflow() -> None:
    bus = EventBus(
        capacities={
            EventPriority.P1_CONTROL: 16,
            EventPriority.P2_USER: 2,
            EventPriority.P3_LIFECYCLE: 2,
            EventPriority.P4_TELEMETRY: 2,
        }
    )
    seen: list[str] = []
    sub = bus.subscribe(lambda ev: seen.append(f"{ev.priority.name}:{ev.correlation_id}"))

    # P1 flood plus P2/P3/P4: weighted burst quotas guarantee lower lanes progress.
    for i in range(10):
        bus.publish(
            make_event(
                EventType.USER_INTERRUPT_REQUESTED,
                source="cli",
                correlation_id=f"p1-{i}",
                payload=ControlRequestPayload(target_task_id=None, reason="int"),
            )
        )
    bus.publish(
        make_event(
            EventType.USER_REQUEST_RECEIVED,
            source="cli",
            correlation_id="p2-0",
            payload=EmptyPayload(),
        )
    )
    bus.publish(
        make_event(
            EventType.TASK_CREATED,
            source="sup",
            correlation_id="p3-0",
            payload=EmptyPayload(),
        )
    )
    bus.publish(
        make_event(
            EventType.RESOURCE_PRESSURE_DETECTED,
            source="mon",
            correlation_id="p4-0",
            payload=ResourcePressurePayload(resource="cpu", utilization=0.5),
            coalesce_key="cpu",
        )
    )
    # Coalesced key updates to latest without growing queue depth.
    bus.publish(
        make_event(
            EventType.RESOURCE_PRESSURE_DETECTED,
            source="mon",
            correlation_id="p4-latest",
            payload=ResourcePressurePayload(resource="cpu", utilization=0.9),
            coalesce_key="cpu",
        )
    )
    assert bus.snapshot()["coalesced_p4"] == 1
    assert bus.snapshot()["depths"]["P4_TELEMETRY"] == 1

    # Non-lossy P2 raises EventQueueFullError on overflow.
    bus.publish(
        make_event(
            EventType.USER_REQUEST_RECEIVED,
            source="cli",
            correlation_id="p2-1",
            payload=EmptyPayload(),
        )
    )
    with pytest.raises(EventQueueFullError):
        bus.publish(
            make_event(
                EventType.USER_REQUEST_RECEIVED,
                source="cli",
                correlation_id="p2-overflow",
                payload=EmptyPayload(),
            )
        )

    # Lossy P4 drops oldest when full instead of raising.
    bus.publish(
        make_event(
            EventType.RESOURCE_PRESSURE_DETECTED,
            source="mon",
            correlation_id="p4-u1",
            payload=ResourcePressurePayload(resource="mem", utilization=0.4),
        )
    )
    bus.publish(
        make_event(
            EventType.RESOURCE_PRESSURE_DETECTED,
            source="mon",
            correlation_id="p4-u2",
            payload=ResourcePressurePayload(resource="mem", utilization=0.6),
        )
    )
    assert bus.snapshot()["dropped_p4"] == 1

    bus.drain_sync(max_events=20)
    assert seen[0] == "P1_CONTROL:p1-0"
    assert "P2_USER:p2-0" in seen[:12]
    assert "P3_LIFECYCLE:p3-0" in seen[:16]
    assert "P4_TELEMETRY:p4-latest" in seen
    assert "P4_TELEMETRY:p4-0" not in seen

    # Idempotent unsubscribe.
    sub.unsubscribe()
    sub.unsubscribe()
    assert bus.snapshot()["subscriber_count"] == 0


def test_event_bus_p0_bypass_and_subscriber_isolation() -> None:
    p0_seen: list[str] = []
    critical_errors: list[str] = []
    bus = EventBus(
        capacities={
            EventPriority.P1_CONTROL: 1,
            EventPriority.P2_USER: 1,
            EventPriority.P3_LIFECYCLE: 1,
            EventPriority.P4_TELEMETRY: 1,
        },
        on_critical_failure=lambda name, _exc: critical_errors.append(name),
    )
    bus.register_safety_handler(lambda ev: p0_seen.append(ev.payload.source))  # type: ignore[union-attr]

    # Saturate P1/P2/P3 first.
    bus.publish(
        make_event(
            EventType.USER_INTERRUPT_REQUESTED,
            source="cli",
            correlation_id="i",
            payload=EmptyPayload(),
        )
    )
    bus.publish(
        make_event(
            EventType.USER_REQUEST_RECEIVED,
            source="cli",
            correlation_id="u",
            payload=EmptyPayload(),
        )
    )
    bus.publish(
        make_event(
            EventType.TASK_CREATED,
            source="sup",
            correlation_id="t",
            payload=EmptyPayload(),
        )
    )
    # P0 bypasses every saturated lane immediately on publish().
    bus.publish(
        make_event(
            EventType.EMERGENCY_STOP_REQUESTED,
            source="hotkey",
            correlation_id="stop-1",
            payload=SystemStopPayload(source="hotkey"),
        )
    )
    assert p0_seen == ["hotkey"]

    # Non-critical subscriber failure is isolated; critical triggers failure hook.
    ok_seen: list[str] = []

    def boom(_ev: RuntimeEvent) -> None:
        raise RuntimeError("telemetry boom")

    bus.subscribe(boom, event_types=frozenset({EventType.SERVICE_STARTED}), critical=False)
    bus.subscribe(
        lambda ev: ok_seen.append(ev.correlation_id),
        event_types=frozenset({EventType.SERVICE_STARTED}),
    )
    bus.drain_sync()
    bus.publish(
        make_event(
            EventType.SERVICE_STARTED,
            source="svc",
            correlation_id="after-boom",
            payload=ServiceEventPayload(service_name="svc"),
        )
    )
    bus.drain_sync()
    assert ok_seen == ["after-boom"]
    assert critical_errors == []
    assert bus.snapshot()["subscriber_errors"] == 1

    bus.subscribe(boom, event_types=frozenset({EventType.SERVICE_FAILED}), critical=True)
    bus.publish(
        make_event(
            EventType.SERVICE_FAILED,
            source="svc",
            correlation_id="crit",
            payload=ServiceEventPayload(service_name="svc"),
        )
    )
    bus.drain_sync()
    assert critical_errors == [EventType.SERVICE_FAILED.value]


# ---------------------------------------------------------------------------
# Unit tests: TaskRegistry state machine & DesktopOwnership
# ---------------------------------------------------------------------------


def test_task_registry_transitions_retention_and_races() -> None:
    reg = TaskRegistry(max_retained_tasks=3, max_non_terminal_tasks=2)
    r1, t1 = reg.create(correlation_id="c1", source="ipc")
    reg.mark_queued(r1.task_id)
    assert reg.mark_running(r1.task_id) is not None

    with pytest.raises(IllegalTaskTransitionError):
        reg.mark_queued(r1.task_id)

    # Duplicate cancel is idempotent and flips token once.
    first = reg.request_cancel(r1.task_id, reason="user_cancel")
    second = reg.request_cancel(r1.task_id, reason="duplicate")
    assert first is not None and first[0].newly_requested is True
    assert first[0].state is TaskState.CANCELLING
    assert first[0].in_flight_at_cancel is True
    assert t1.is_cancelled is True
    assert second is not None and second[0].newly_requested is False

    # Late completion when action already committed cleanly records already_completed honestly.
    done = reg.finish(r1.task_id, ok=True, executed_actions=1)
    assert done["state"] == TaskState.COMPLETED.value
    assert done["cancel_outcome"] == "already_completed"

    # Terminal states cannot be overwritten.
    ignored = reg.finish(r1.task_id, ok=False, error_code="late_err", cancelled=True)
    assert ignored["ignored"] is True
    assert ignored["state"] == TaskState.COMPLETED.value
    term_cancel = reg.request_cancel(r1.task_id)
    assert term_cancel is not None and term_cancel[0].already_terminal is True

    # Non-terminal cap rejects overflow explicitly.
    r2, _ = reg.create(correlation_id="c2", source="ipc")
    r3, _ = reg.create(correlation_id="c3", source="ipc")
    with pytest.raises(TaskQueueFullError):
        reg.create(correlation_id="c4", source="ipc")

    # Bounded retention evicts oldest terminal records, never active/queued tasks.
    reg.mark_running(r2.task_id)
    reg.finish(r2.task_id, ok=True)
    reg.mark_running(r3.task_id)
    reg.finish(r3.task_id, ok=False, error_code="boom")
    r4, _ = reg.create(correlation_id="c4", source="ipc")
    reg.mark_running(r4.task_id)
    reg.finish(r4.task_id, ok=True)
    counts = reg.counts()
    assert counts["retained"] == 3
    assert counts["evicted"] == 1
    assert reg.get(r1.task_id) is None


def test_desktop_ownership_mutual_exclusion_and_cancellation() -> None:
    ownership = DesktopOwnership()
    reg = TaskRegistry()
    r1, t1 = reg.create(correlation_id="c1", source="ipc")
    r2, t2 = reg.create(correlation_id="c2", source="ipc")

    lease1 = ownership.try_acquire(r1.task_id, r1.generation, token=t1)
    assert lease1 is not None
    assert ownership.is_held_by(r1.task_id, r1.generation)
    assert ownership.try_acquire(r2.task_id, r2.generation, token=t2) is None

    # Cancelled waiter exits promptly without acquiring.
    acquired: list[object] = []

    def waiter() -> None:
        acquired.append(ownership.acquire(r2.task_id, r2.generation, token=t2, timeout=2.0))

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.01)
    t2.cancel("user_cancel")
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert acquired == [None]

    assert ownership.release(lease1) is True
    assert not ownership.is_held_by(r1.task_id, r1.generation)
    # Revoked generation cannot re-acquire.
    assert ownership.try_acquire(r1.task_id, r1.generation) is None


# ---------------------------------------------------------------------------
# Concurrency tests: Supervisor, zero-poll cancel, serialization, isolation
# ---------------------------------------------------------------------------


def test_async_model_cancel_wakes_without_polling() -> None:
    stop_event = threading.Event()
    hooks: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
    started = threading.Event()

    def register(loop: asyncio.AbstractEventLoop, ev: asyncio.Event) -> Any:
        entry = (loop, ev)
        hooks.append(entry)

        def unregister() -> None:
            if entry in hooks:
                hooks.remove(entry)

        return unregister

    class SlowModel:
        async def propose(self, **kwargs: Any) -> Any:
            started.set()
            await asyncio.sleep(5.0)
            raise AssertionError("should have cancelled")

    prepared = PreparedRequest(
        observation={"image": b"\x00", "mime_type": "image/png"},
        instruction="click",
        history=[],
        schema={},
    )

    result_box: list[BaseException | None] = []
    cancel_at: list[float] = []
    done_at: list[float] = []

    def run() -> None:
        try:
            asyncio.run(
                await_model_plan_cancellable(
                    SlowModel(), prepared, stop_event=stop_event, register_cancel=register
                )
            )
            result_box.append(None)
        except BaseException as exc:
            done_at.append(time.monotonic())
            result_box.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(timeout=2.0)
    assert len(hooks) == 1
    loop, ev = hooks[0]
    cancel_at.append(time.monotonic())
    loop.call_soon_threadsafe(ev.set)
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert isinstance(result_box[0], ModelDecisionCancelled)
    assert (done_at[0] - cancel_at[0]) * 1000.0 < 100.0
    assert hooks == []


def test_supervisor_accepts_control_and_serializes_tasks() -> None:
    sup = AgentSupervisor(max_queued_tasks=4, lag_probe_interval_s=0.05)
    sup.start()
    try:
        entered = threading.Event()
        release = threading.Event()
        in_flight = 0
        max_in_flight = 0
        count_lock = threading.Lock()
        order: list[str] = []

        def slow_runner(ctx: TaskExecutionContext) -> TaskOutcome:
            nonlocal in_flight, max_in_flight
            ctx.report_phase("proposing")
            with count_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                order.append(ctx.task_id)
            entered.set()
            release.wait(timeout=3.0)
            with count_lock:
                in_flight -= 1
            return TaskOutcome(value="ok1", ok=True, executed_actions=1)

        def fast_runner(ctx: TaskExecutionContext) -> TaskOutcome:
            nonlocal in_flight, max_in_flight
            assert ctx.is_execution_allowed()
            with count_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                order.append(ctx.task_id)
                in_flight -= 1
            return TaskOutcome(value="ok2", ok=True)

        def boom_runner(_ctx: TaskExecutionContext) -> TaskOutcome:
            raise RuntimeError("task exploded")

        h1 = sup.submit(slow_runner, source="t1", instruction_chars=10)
        assert entered.wait(timeout=2.0)

        # While task 1 blocks, submit task 2 (boom), task 3 (cancel before run), task 4 (ok).
        h2 = sup.submit(boom_runner, source="t2")
        h3 = sup.submit(fast_runner, source="t3")
        h4 = sup.submit(fast_runner, source="t4")

        status = sup.status_snapshot()
        assert status["running"] is True
        assert status["tasks"]["active"] == 1
        assert status["tasks"]["queued"] == 3

        ack3 = sup.cancel_task(h3.task_id, reason="user_cancel")
        assert ack3 is not None and ack3.state is TaskState.CANCELLED
        assert h3.wait(timeout=1.0) is not None

        release.set()
        o1 = h1.wait(timeout=2.0)
        o2 = h2.wait(timeout=2.0)
        o4 = h4.wait(timeout=2.0)
        assert o1 is not None and o1.ok is True
        assert o2 is not None and o2.ok is False and o2.error_code == "RuntimeError"
        assert o4 is not None and o4.ok is True
        assert max_in_flight == 1
        assert h3.task_id not in order
        assert order == [h1.task_id, h4.task_id]
    finally:
        report = sup.shutdown(timeout=2.0)
        assert report["clean"] is True
        assert report["unresolved_tasks"] == []
        # Repeated shutdown is idempotent.
        report2 = sup.shutdown(timeout=1.0)
        assert report2["clean"] is True


def test_supervisor_emergency_stop_bypasses_saturated_queue_and_stalled_subscriber() -> None:
    stopped_sources: list[str] = []
    sup = AgentSupervisor(
        max_queued_tasks=4,
        on_emergency_stop=lambda src: stopped_sources.append(src),
    )
    sup.bus.subscribe(lambda _ev: time.sleep(0.3), event_types=frozenset({EventType.TASK_STARTED}))
    sup.start()
    try:
        entered = threading.Event()
        cancelled_seen = threading.Event()

        def blocking_runner(ctx: TaskExecutionContext) -> TaskOutcome:
            entered.set()
            if ctx.cancel_event.wait(timeout=3.0):
                cancelled_seen.set()
                return TaskOutcome(value=None, ok=False, error_code="stopped", cancelled=True)
            return TaskOutcome(value="bad", ok=True)

        h1 = sup.submit(blocking_runner, source="ipc")
        assert entered.wait(timeout=2.0)
        started = time.monotonic()
        acks = sup.emergency_stop(source="hotkey")
        ack_ms = (time.monotonic() - started) * 1000.0
        assert stopped_sources == ["hotkey"]
        assert ack_ms < 100.0
        assert any(ack.task_id == h1.task_id for ack in acks)
        assert cancelled_seen.wait(timeout=1.0)
        out = h1.wait(timeout=2.0)
        assert out is not None and out.cancelled is True
    finally:
        assert sup.shutdown(timeout=2.0)["clean"] is True


def test_supervisor_repeated_start_shutdown_no_leaked_threads() -> None:
    for _ in range(3):
        sup = AgentSupervisor(lag_probe_interval_s=0.05)
        sup.start()
        h = sup.submit(lambda _ctx: TaskOutcome(value="ok", ok=True), source="test")
        out = h.wait(timeout=2.0)
        assert out is not None and out.ok is True
        report = sup.shutdown(timeout=2.0)
        assert report["clean"] is True
    leaked = [t.name for t in threading.enumerate() if t.name == "skynet-supervisor"]
    assert leaked == []


# ---------------------------------------------------------------------------
# Integration & Security tests over real agent.sock
# ---------------------------------------------------------------------------


def test_agent_service_socket_concurrent_submit_status_cancel_and_security(
    tmp_path: Path,
) -> None:
    sock = tmp_path / "agent.sock"
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    daemon = _FakeDaemon()
    service = AgentService(
        agent_socket=sock,
        daemon_socket=tmp_path / "absent",
        audit=audit,
        daemon_factory=lambda: (daemon, "sess-rt"),
    )
    service.start()
    try:
        # 1. Start a blocking instruction on one socket connection.
        daemon.release_propose.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            do_future = pool.submit(
                send_agent_request,
                sock,
                "agent.do",
                {"instruction": "focus firefox"},
                timeout=5.0,
            )
            assert daemon.propose_entered.wait(timeout=2.0)

            # 2. Control ops stay responsive while task 1 is in flight.
            status = send_agent_request(sock, "agent.status", timeout=2.0)
            assert status["ok"] is True
            assert status["result"]["runtime"]["tasks"]["active"] == 1

            rt = send_agent_request(sock, "agent.runtime_status", timeout=2.0)
            assert rt["ok"] is True
            assert rt["result"]["desktop_ownership"]["held"] is True

            # 3. Second request submits cleanly while first is running; raw text is never exposed.
            sub = send_agent_request(
                sock,
                "agent.submit",
                {"instruction": "focus firefox secret-sentinel-xyz"},
                timeout=2.0,
            )
            assert sub["ok"] is True
            tid2 = sub["result"]["task_id"]
            tstat = send_agent_request(sock, "agent.task_status", {"task_id": tid2}, timeout=2.0)
            assert tstat["ok"] is True
            assert tstat["result"]["state"] == "queued"
            assert "secret-sentinel-xyz" not in str(tstat)
            assert "secret-sentinel-xyz" not in str(rt)

            # 4. Malformed control requests fail closed.
            bad_cancel = send_agent_request(sock, "agent.cancel", {}, timeout=2.0)
            assert bad_cancel["ok"] is False and bad_cancel["error"]["code"] == "invalid_request"
            bad_limit = send_agent_request(sock, "agent.tasks", {"limit": 9999}, timeout=2.0)
            assert bad_limit["ok"] is False and bad_limit["error"]["code"] == "invalid_request"

            # 5. Cancel queued task 2 before it touches the daemon.
            cancel2 = send_agent_request(sock, "agent.cancel", {"task_id": tid2}, timeout=2.0)
            assert cancel2["ok"] is True and cancel2["result"]["state"] == "cancelled"

            # 6. Cancel active task 1, then release blocked daemon.propose.
            active_tid = rt["result"]["active_task_id"]
            cancel1 = send_agent_request(sock, "agent.cancel", {"task_id": active_tid}, timeout=2.0)
            assert cancel1["ok"] is True and cancel1["result"]["state"] == "cancelling"
            assert cancel1["result"]["in_flight_at_cancel"] is True

            daemon.release_propose.set()
            reply1 = do_future.result(timeout=5.0)
            assert reply1["ok"] is True
            assert reply1["result"]["ok"] is False
            assert reply1["result"]["error"] == "task_cancelled"
            # Task-level cancel does NOT pause the whole session.
            assert reply1["result"]["state"] == "idle"
            assert len(daemon.calls) == 1

        # 7. After task cancel, runtime remains healthy for subsequent tasks.
        sub_after = send_agent_request(
            sock, "agent.do", {"instruction": "focus firefox"}, timeout=3.0
        )
        assert sub_after["ok"] is True and sub_after["result"]["ok"] is True
        assert len(daemon.calls) == 2
    finally:
        service.stop_serving()


def test_cancelled_task_cannot_dispatch_subsequent_mutation(tmp_path: Path) -> None:
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    daemon = _FakeDaemon()
    session = AgentSession(daemon=daemon, audit=audit, session_id="sess-guard")
    cancel_event = threading.Event()
    cancel_event.set()
    res = session.run_instruction(
        "focus firefox",
        cancel_event=cancel_event,
        execution_guard=lambda: False,
    )
    assert res.ok is False
    assert res.error == "task_cancelled"
    assert res.state == "idle"
    assert daemon.calls == []


def test_daemon_policy_denial_remains_authoritative_through_supervisor(tmp_path: Path) -> None:
    sock = tmp_path / "agent.sock"
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    daemon = _FakeDaemon(deny=True)
    service = AgentService(
        agent_socket=sock,
        daemon_socket=tmp_path / "absent",
        audit=audit,
        daemon_factory=lambda: (daemon, "sess-deny"),
    )
    service.start()
    try:
        reply = send_agent_request(sock, "agent.do", {"instruction": "focus firefox"}, timeout=3.0)
        assert reply["ok"] is True
        assert reply["result"]["ok"] is False
        assert "policy_denied" in reply["result"]["error"]
    finally:
        service.stop_serving()


def test_agent_service_queue_flood_and_emergency_stop_under_load(tmp_path: Path) -> None:
    sock = tmp_path / "agent.sock"
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    daemon = _FakeDaemon()
    daemon.release_propose.clear()
    service = AgentService(
        agent_socket=sock,
        daemon_socket=tmp_path / "absent",
        audit=audit,
        daemon_factory=lambda: (daemon, "sess-flood"),
    )
    service.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            active_future = pool.submit(
                send_agent_request,
                sock,
                "agent.do",
                {"instruction": "focus firefox"},
                timeout=5.0,
            )
            assert daemon.propose_entered.wait(timeout=2.0)

            # Fill bounded pending queue (default max_queued_tasks=16), then verify service_busy.
            queued_ids: list[str] = []
            for _ in range(16):
                sub = send_agent_request(
                    sock, "agent.submit", {"instruction": "focus firefox"}, timeout=2.0
                )
                assert sub["ok"] is True
                queued_ids.append(sub["result"]["task_id"])

            overflow = send_agent_request(
                sock, "agent.submit", {"instruction": "focus firefox"}, timeout=2.0
            )
            assert overflow["ok"] is False
            assert overflow["error"]["code"] == "service_busy"

            # Emergency stop succeeds even while active task blocks and queue is full.
            t0 = time.monotonic()
            stop_reply = send_agent_request(sock, "agent.stop", {"source": "test"}, timeout=2.0)
            assert (time.monotonic() - t0) * 1000.0 < 200.0
            assert stop_reply["ok"] is True
            assert stop_reply["result"]["agent_paused"] is True

            # Queued tasks are cancelled without executing.
            for tid in queued_ids:
                tstat = send_agent_request(sock, "agent.task_status", {"task_id": tid}, timeout=2.0)
                assert tstat["result"]["state"] == "cancelled"

            daemon.release_propose.set()
            active_reply = active_future.result(timeout=5.0)
            assert active_reply["ok"] is True
            assert active_reply["result"]["ok"] is False
            assert active_reply["result"]["state"] == "paused"
            assert len(daemon.calls) == 1
    finally:
        service.stop_serving()


def test_shutdown_with_pending_handles_resolves_without_nested_lock() -> None:
    sup = AgentSupervisor()
    sup.start()
    entered = threading.Event()
    release = threading.Event()

    def active(ctx: TaskExecutionContext) -> TaskOutcome:
        entered.set()
        release.wait(2)
        return TaskOutcome(None, False, cancelled=ctx.token.is_cancelled)

    running = sup.submit(active)
    assert entered.wait(2)
    queued = sup.submit(lambda _: pytest.fail("cancelled queue item ran"))
    reports = []
    shutdown = threading.Thread(target=lambda: reports.append(sup.shutdown(timeout=2)), daemon=True)
    shutdown.start()
    try:
        assert queued.wait(1) is not None
    finally:
        release.set()
    shutdown.join(3)
    assert not shutdown.is_alive()
    assert reports[0]["clean"]
    assert running.done


def test_cancelled_pending_items_reclaim_capacity() -> None:
    sup = AgentSupervisor(max_queued_tasks=2)
    sup.start()
    entered = threading.Event()
    release = threading.Event()

    def active(_: TaskExecutionContext) -> TaskOutcome:
        entered.set()
        release.wait(2)
        return TaskOutcome(None, True)

    running = sup.submit(active)
    assert entered.wait(2)
    queued = sup.submit(lambda _: pytest.fail("cancelled queue item ran"))
    retained = sup.submit(lambda _: TaskOutcome("first", True))
    try:
        assert sup.cancel_task(queued.task_id).newly_requested
        assert not sup.cancel_task(queued.task_id).newly_requested
        replacement = sup.submit(lambda _: TaskOutcome("second", True))
        assert queued.wait(1).cancelled
    finally:
        release.set()
        running.wait(2)
        retained.wait(2)
        if "replacement" in locals():
            assert replacement.wait(2).ok
        sup.shutdown(timeout=2)


def test_submission_linearizes_with_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    sup = AgentSupervisor()
    sup.start()
    active = threading.Event()
    release = threading.Event()
    creating = threading.Event()
    create_release = threading.Event()
    original_create = sup.registry.create

    def block_create(**kwargs: Any) -> Any:
        creating.set()
        assert create_release.wait(2)
        return original_create(**kwargs)

    def runner(ctx: TaskExecutionContext) -> TaskOutcome:
        active.set()
        release.wait(2)
        return TaskOutcome(None, False, cancelled=ctx.token.is_cancelled)

    h = sup.submit(runner)
    assert active.wait(2)
    monkeypatch.setattr(sup.registry, "create", block_create)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            submission = pool.submit(sup.submit, lambda _: pytest.fail("queued task ran"))
            assert creating.wait(2)
            stopping = pool.submit(sup.shutdown, timeout=2)
            create_release.set()
            queued = submission.result(2)
            assert queued.wait(1).cancelled
            release.set()
            assert stopping.result(3)["clean"]
        assert h.done
        with pytest.raises(RuntimeError, match="not accepting"):
            sup.submit(runner)
    finally:
        create_release.set()
        release.set()
        sup.shutdown(timeout=2)


def test_emergency_fence_precedes_safety_callback() -> None:
    entered = threading.Event()
    release = threading.Event()
    sup = AgentSupervisor(on_emergency_stop=lambda _: (entered.set(), release.wait(2)))
    sup.start()
    stop = threading.Thread(target=sup.emergency_stop, daemon=True)
    stop.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="not accepting"):
            sup.submit(lambda _: pytest.fail("post-stop submission accepted"))
        with pytest.raises(RuntimeError):
            sup.resume_after_stop()
    finally:
        release.set()
        stop.join(2)
    sup.resume_after_stop()
    assert sup.submit(lambda _: TaskOutcome(None, True)).wait(2).ok
    assert sup.shutdown()["clean"]


def test_cancel_before_ownership_acquisition(monkeypatch: pytest.MonkeyPatch) -> None:
    sup = AgentSupervisor()
    entered = threading.Event()
    release = threading.Event()
    acquire = sup.ownership.try_acquire

    def gated_acquire(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(2)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(sup.ownership, "try_acquire", gated_acquire)
    sup.start()
    try:
        handle = sup.submit(lambda _: pytest.fail("cancelled worker executed"))
        assert entered.wait(2)
        assert sup.cancel_task(handle.task_id).state is TaskState.CANCELLING
        release.set()
        assert handle.wait(2).cancelled
        assert not sup.ownership.snapshot()["held"]
    finally:
        release.set()
        assert sup.shutdown()["clean"]


def test_blocking_subscriber_does_not_block_scheduler_and_restart_fences_worker() -> None:
    sup = AgentSupervisor()
    entered = threading.Event()
    release = threading.Event()

    def subscriber(_: RuntimeEvent) -> None:
        entered.set()
        assert release.wait(5)

    sub = sup.bus.subscribe(subscriber, event_types=frozenset({EventType.SERVICE_STARTED}))
    sup.start()
    try:
        assert entered.wait(2)
        assert sup.submit(lambda _: TaskOutcome(None, True)).wait(2).ok
        report = sup.shutdown(timeout=0.1)
        assert not report["clean"]
        assert "skynet-events" in report["unresolved_services"]
        with pytest.raises(RuntimeError, match="previous supervisor"):
            sup.start()
    finally:
        release.set()
        sub.unsubscribe()
        assert sup.shutdown(timeout=2)["clean"]
    sup.start()
    assert sup.shutdown()["clean"]


def test_stalled_execution_is_reported_and_cannot_restart() -> None:
    sup = AgentSupervisor()
    entered = threading.Event()
    release = threading.Event()

    def runner(ctx: TaskExecutionContext) -> TaskOutcome:
        entered.set()
        assert release.wait(5)
        assert not ctx.is_execution_allowed()
        return TaskOutcome(None, False, cancelled=True)

    sup.start()
    handle = sup.submit(runner)
    try:
        assert entered.wait(2)
        report = sup.shutdown(timeout=0.1)
        assert not report["clean"]
        assert handle.task_id in report["unresolved_tasks"]
        with pytest.raises(RuntimeError, match="previous supervisor"):
            sup.start()
    finally:
        release.set()
        assert handle.wait(2).cancelled
        assert sup.shutdown(timeout=2)["clean"]


def test_event_saturation_hook_can_reenter_bus() -> None:
    snapshots = []
    bus = EventBus(
        capacities={EventPriority.P2_USER: 1},
        on_saturation=lambda _: snapshots.append(bus.snapshot()),
    )
    event = make_event(
        EventType.USER_MESSAGE_RECEIVED, source="test", correlation_id="1", payload=EmptyPayload()
    )
    bus.publish(event)
    done = threading.Event()

    def publish() -> None:
        with pytest.raises(EventQueueFullError):
            bus.publish(event)
        done.set()

    producer = threading.Thread(target=publish, daemon=True)
    producer.start()
    assert done.wait(2)
    assert len(snapshots) == 1


def test_critical_subscriber_failure_fences_pending_work() -> None:
    sup = AgentSupervisor()
    entered = threading.Event()
    fail = threading.Event()
    active = threading.Event()

    def subscriber(_: RuntimeEvent) -> None:
        entered.set()
        assert fail.wait(2)
        raise ValueError("critical service failed")

    def runner(ctx: TaskExecutionContext) -> TaskOutcome:
        active.set()
        assert ctx.cancel_event.wait(2)
        return TaskOutcome(None, False, cancelled=True)

    sub = sup.bus.subscribe(
        subscriber, event_types=frozenset({EventType.SERVICE_STARTED}), critical=True
    )
    sup.start()
    try:
        assert entered.wait(2)
        handle = sup.submit(runner)
        assert active.wait(2)
        queued = sup.submit(lambda _: pytest.fail("queued work survived failure"))
        fail.set()
        assert queued.wait(2).cancelled
        assert handle.wait(2).cancelled
        assert sup.status_snapshot()["failed"]
        assert not sup.is_running
        with pytest.raises(RuntimeError):
            sup.submit(runner)
    finally:
        fail.set()
        sub.unsubscribe()
        assert sup.shutdown()["clean"]


def test_scheduler_submission_failure_resolves_handle_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sup = AgentSupervisor()
    sup.start()
    try:
        assert sup._executor is not None

        def reject_worker(*_args: Any) -> Any:
            raise RuntimeError("executor unavailable")

        monkeypatch.setattr(sup._executor, "submit", reject_worker)
        handle = sup.submit(lambda _: pytest.fail("failed executor ran a task"))
        outcome = handle.wait(2)
        assert outcome is not None and outcome.error_code == "scheduler_failed"
        assert sup._thread is not None
        sup._thread.join(2)
        assert sup.status_snapshot()["failed"]
        assert not sup.is_running
        with pytest.raises(RuntimeError):
            sup.submit(lambda _: TaskOutcome(None, True))
    finally:
        assert sup.shutdown()["clean"]


def test_partial_startup_failure_joins_dispatcher_before_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sup = AgentSupervisor()
    original_start = threading.Thread.start

    def fail_scheduler(thread: threading.Thread) -> None:
        if thread.name == "skynet-supervisor":
            raise RuntimeError("controlled thread startup failure")
        original_start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_scheduler)
        with pytest.raises(RuntimeError, match="startup failed"):
            sup.start()
    assert not sup.is_running
    assert sup.status_snapshot()["failed"]
    sup.start()
    try:
        result = sup.submit(lambda _: TaskOutcome(None, True)).wait(2)
        assert result is not None and result.ok
    finally:
        assert sup.shutdown()["clean"]


def test_duplicate_cancel_cannot_acknowledge_before_token_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = TaskRegistry()
    record, token = registry.create(correlation_id="duplicate", source="test")
    registry.mark_running(record.task_id)
    entered = threading.Event()
    release = threading.Event()
    duplicate_entered = threading.Event()
    original = type(token).cancel

    def hold_cancel(self: Any, reason: str) -> bool:
        entered.set()
        assert release.wait(2)
        return original(self, reason)

    def duplicate() -> bool:
        duplicate_entered.set()
        assert registry.request_cancel(record.task_id) is not None
        return token.is_cancelled

    monkeypatch.setattr(type(token), "cancel", hold_cancel)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(registry.request_cancel, record.task_id)
        try:
            assert entered.wait(2)
            second = pool.submit(duplicate)
            assert duplicate_entered.wait(2)
            with pytest.raises(TimeoutError):
                second.result(0.05)
        finally:
            release.set()
        assert first.result(2) is not None
        assert second.result(2)


def test_async_submit_reports_phase_without_stream(tmp_path: Path) -> None:
    daemon = _FakeDaemon()
    daemon.release_propose.clear()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_factory=lambda: (daemon, "phase"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    try:
        response = service.dispatch("submit", "agent.submit", {"instruction": "focus firefox"})
        assert response["ok"]
        assert daemon.propose_entered.wait(2)
        task = service.supervisor.registry.get(response["result"]["task_id"])
        assert task is not None and task["phase"] == "acting"
    finally:
        daemon.release_propose.set()
        service.stop_serving()


def test_resume_rejected_during_daemon_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entered, release = threading.Event(), threading.Event()

    def stop_daemon(**kwargs: Any) -> dict[str, bool]:
        entered.set()
        assert release.wait(5)
        return {"control_sent": True, "stop_sent": False}

    monkeypatch.setattr("skynet_agent.service.signal_daemon_stop", stop_daemon)
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_factory=lambda: (_FakeDaemon(), "stop"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            stopping = pool.submit(service.dispatch, "stop", "agent.stop", {})
            try:
                assert entered.wait(2)
                assert not service.dispatch("resume", "agent.resume", {})["ok"]
                assert not service.dispatch(
                    "submit", "agent.submit", {"instruction": "focus firefox"}
                )["ok"]
            finally:
                release.set()
            assert stopping.result(2)["ok"]
        assert service.dispatch("resume", "agent.resume", {})["ok"]
    finally:
        release.set()
        service.stop_serving()


def test_slow_observer_cannot_block_healthy_observer() -> None:
    entered, release, healthy = threading.Event(), threading.Event(), threading.Event()
    sup = AgentSupervisor()

    def slow(_: RuntimeEvent) -> None:
        entered.set()
        assert release.wait(5)

    event_types = frozenset({EventType.SERVICE_STARTED})
    sup.bus.subscribe(slow, event_types=event_types)
    sup.bus.subscribe(lambda _: healthy.set(), event_types=event_types)
    sup.start()
    try:
        assert entered.wait(2)
        assert healthy.wait(1)
    finally:
        release.set()
        assert sup.shutdown()["clean"]


def test_control_socket_survives_partial_execution_clients(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import socket

    monkeypatch.setattr("skynet_agent.service.MAX_CONCURRENT_CLIENTS", 2)
    path = tmp_path / "agent.sock"
    service = AgentService(
        agent_socket=path,
        daemon_factory=lambda: (_FakeDaemon(), "control"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    clients = [socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(2)]
    service.start()
    try:
        for client in clients:
            client.connect(str(path))
            client.sendall(b'{"op":')
        deadline = time.monotonic() + 2
        while service.dispatch("status", "agent.status", {})["result"]["active_connections"] < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert send_agent_request(path, "agent.runtime_status", timeout=2)["ok"]
        assert send_agent_request(path, "agent.status", timeout=2)["ok"]
        assert send_agent_request(path, "agent.tasks", timeout=2)["ok"]
        assert send_agent_request(path, "agent.stop", timeout=2)["ok"]
    finally:
        for client in clients:
            client.close()
        service.stop_serving()


def test_cancelling_phase_and_terminal_record_are_immutable() -> None:
    registry = TaskRegistry()
    record, _ = registry.create(correlation_id="immutable", source="test")
    registry.mark_running(record.task_id)
    registry.request_cancel(record.task_id)
    cancelling = registry.get(record.task_id)
    registry.update_phase(record.task_id, "acting")
    assert registry.get(record.task_id) == cancelling
    registry.finish(record.task_id, ok=False, cancelled=True)
    terminal = registry.get(record.task_id)
    registry.record_action_fence(record.task_id, True)
    assert registry.get(record.task_id) == terminal


def test_failed_stop_requires_new_successful_ack(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    acknowledged = False

    def daemon_stop(**_: Any) -> dict[str, bool]:
        return {"control_sent": acknowledged, "stop_sent": False}

    monkeypatch.setattr("skynet_agent.service.signal_daemon_stop", daemon_stop)
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        control_socket=tmp_path / "daemon-control.sock",
        daemon_factory=lambda: (_FakeDaemon(), "failed-stop"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    try:
        assert not service.dispatch("stop", "agent.stop", {})["result"]["stopped"]
        resume = service.dispatch("resume", "agent.resume", {})
        assert not resume["ok"]
        assert resume["error"]["code"] == "runtime_unavailable"
        assert "press Emergency stop again" in resume["error"]["message"]
        acknowledged = True
        assert service.dispatch("stop", "agent.stop", {})["result"]["stopped"]
        assert service.dispatch("resume", "agent.resume", {})["ok"]
    finally:
        service.stop_serving()


def test_task_notifications_have_state_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release, seen = threading.Event(), threading.Event(), threading.Event()
    sup = AgentSupervisor()
    publish = sup._publish_notification
    received: list[RuntimeEvent] = []

    def delay_queued(event_type: EventType, **kwargs: Any) -> None:
        if event_type is EventType.TASK_QUEUED:
            entered.set()
            assert release.wait(5)
        publish(event_type, **kwargs)

    def collect(event: RuntimeEvent) -> None:
        if event.task_id == blocker.task_id:
            return
        received.append(event)
        if len(received) == 2:
            seen.set()

    hold_entered, hold_release = threading.Event(), threading.Event()
    sup.start()

    def hold(_: TaskExecutionContext) -> TaskOutcome:
        hold_entered.set()
        hold_release.wait(5)
        return TaskOutcome(None, True)

    blocker = sup.submit(hold)
    assert hold_entered.wait(2)
    monkeypatch.setattr(sup, "_publish_notification", delay_queued)
    sup.bus.subscribe(
        collect, event_types=frozenset({EventType.TASK_QUEUED, EventType.TASK_CANCELLED})
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            submitting = pool.submit(sup.submit, lambda _: pytest.fail("cancelled task executed"))
            try:
                assert entered.wait(2)
                task_id = next(
                    task["task_id"]
                    for task in sup.registry.list_tasks()
                    if task["state"] == "queued"
                )
                assert sup.cancel_task(task_id).state is TaskState.CANCELLED
            finally:
                release.set()
            assert submitting.result(2).wait(2).cancelled
        assert seen.wait(2)
        assert [event.event_type for event in received] == [
            EventType.TASK_CANCELLED,
            EventType.TASK_QUEUED,
        ]
        assert received[0].payload.revision > received[1].payload.revision  # type: ignore[union-attr]
        assert sup.registry.get(task_id)["revision"] == received[0].payload.revision  # type: ignore[union-attr]
    finally:
        release.set()
        hold_release.set()
        assert blocker.wait(2)
        assert sup.shutdown()["clean"]


def test_async_observer_mailbox_overflow_isolated() -> None:
    entered, release = threading.Event(), threading.Event()
    healthy = threading.Semaphore(0)
    sup = AgentSupervisor()
    event_types = frozenset({EventType.USER_MESSAGE_RECEIVED})

    async def slow(_: RuntimeEvent) -> None:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.001)

    sup.bus.subscribe(slow, event_types=event_types)
    sup.bus.subscribe(lambda _: healthy.release(), event_types=event_types)
    sup.start()
    try:
        for i in range(300):
            sup.bus.publish(
                make_event(
                    EventType.USER_MESSAGE_RECEIVED,
                    source="test",
                    correlation_id=str(i),
                    payload=EmptyPayload(),
                )
            )
            assert healthy.acquire(timeout=2)
            assert entered.wait(2)
        snap = sup.bus.snapshot()
        assert snap["subscriber_overflows"] == 1
        assert snap["notification_gap_count"] >= 1
        assert snap["subscriber_count"] == 1
    finally:
        release.set()
        assert sup.shutdown()["clean"]


def test_observer_subscription_capacity_is_bounded() -> None:
    bus = EventBus()
    subscriptions = [bus.subscribe(lambda _event: None) for _ in range(16)]
    with pytest.raises(RuntimeError, match="subscriber capacity"):
        bus.subscribe(lambda _event: None)
    subscriptions.pop().unsubscribe()
    subscriptions.append(bus.subscribe(lambda _event: None))
    for subscription in subscriptions:
        subscription.unsubscribe()


def test_stale_resume_cannot_override_new_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entered, release = threading.Event(), threading.Event()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_factory=lambda: (_FakeDaemon(), "epoch"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    gate = service._audit_gate

    def held_gate(req_id: str) -> dict[str, Any] | None:
        entered.set()
        assert release.wait(5)
        return gate(req_id)

    try:
        assert service.dispatch("stop1", "agent.stop", {})["ok"]
        monkeypatch.setattr(service, "_audit_gate", held_gate)
        with ThreadPoolExecutor(max_workers=1) as pool:
            resuming = pool.submit(service.dispatch, "resume1", "agent.resume", {})
            try:
                assert entered.wait(2)
                assert service.dispatch("stop2", "agent.stop", {})["ok"]
            finally:
                release.set()
            assert not resuming.result(2)["ok"]
        assert service.dispatch("resume2", "agent.resume", {})["ok"]
    finally:
        release.set()
        service.stop_serving()


def test_stale_resume_cannot_override_daemon_health_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entered, release = threading.Event(), threading.Event()
    audit = AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal")
    peer = SocketDaemonPeer(tmp_path / "daemon.sock", task_fencing=True)
    service = AgentService(
        agent_socket=tmp_path / "agent.sock", daemon_factory=lambda: (peer, "health"), audit=audit
    )
    service.start()
    service._daemon = peer
    service._session = AgentSession(daemon=peer, audit=audit, session_id="health")
    gate = service._audit_gate

    def held_gate(req_id: str) -> dict[str, Any] | None:
        entered.set()
        assert release.wait(5)
        return gate(req_id)

    monkeypatch.setattr(service, "_audit_gate", held_gate)
    monkeypatch.setattr(peer, "session_health", lambda: {"active": False})
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            resuming = pool.submit(service.dispatch, "resume1", "agent.resume", {})
            try:
                assert entered.wait(2)
                service._supervised_idle_heartbeat()
            finally:
                release.set()
            assert not resuming.result(2)["ok"]
        assert service.dispatch("resume2", "agent.resume", {})["ok"]
    finally:
        release.set()
        service.stop_serving()


def test_partial_control_request_deadline_reclaims_slot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import socket

    monkeypatch.setattr("skynet_agent.service.MAX_CONTROL_CLIENTS", 1)
    monkeypatch.setattr("skynet_agent.service.REQUEST_READ_TIMEOUT_S", 0.15)
    path = tmp_path / "agent.sock"
    control = path.with_suffix(".ctl")
    service = AgentService(
        agent_socket=path,
        daemon_factory=lambda: (_FakeDaemon(), "deadline"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(control))
            client.sendall(b'{"op":')
            with client.makefile("rb") as reader:
                assert b"invalid_request" in reader.readline()
                assert reader.read(1) == b""
        deadline = time.monotonic() + 2
        while not send_agent_request(path, "agent.status", timeout=2)["ok"]:
            assert time.monotonic() < deadline
        rejected = send_agent_request(control, "agent.submit", {"instruction": "focus firefox"})
        assert not rejected["ok"]
    finally:
        service.stop_serving()


def test_service_shutdown_closes_half_open_connections_and_restarts(tmp_path: Path) -> None:
    import socket

    path = tmp_path / "agent.sock"
    service = AgentService(
        agent_socket=path,
        daemon_factory=lambda: (_FakeDaemon(), "restart"),
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
    )
    service.start()
    service.stop_serving()
    warm_fds = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(2):
        service.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(path))
                client.sendall(b'{"op":')
                deadline = time.monotonic() + 2
                while (
                    service.dispatch("status", "agent.status", {})["result"]["active_connections"]
                    == 0
                ):
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                service.stop_serving()
                assert service._last_service_shutdown["clean"]
                assert client.recv(4096) == b""
        finally:
            service.stop_serving()
        assert len(list(Path("/proc/self/fd").iterdir())) <= warm_fds
