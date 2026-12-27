"""Deterministic phase gates for user modifications and stale execution authority."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.runtime.plans import TaskPlan
from skynet_agent.runtime.supervisor import AgentSupervisor, TaskExecutionContext, TaskOutcome
from skynet_agent.service import AgentService, send_agent_request


@pytest.mark.parametrize("phase", ["proposing", "confirming", "acting", "verifying"])
def test_revision_fences_old_attempt_and_reuses_finished_step(phase: str) -> None:
    entered = threading.Event()
    allow_exit = threading.Event()
    revised = threading.Event()
    calls: list[tuple[str, int]] = []
    contexts: list[TaskExecutionContext] = []
    fences: list[int] = []

    def fence(generation: int, timeout: float) -> bool:
        fences.append(generation)
        return True

    supervisor = AgentSupervisor(on_active_cancel=fence)
    plan = TaskPlan.create(
        "Update desktop",
        "desktop",
        "verified",
        ["completed setup", "obsolete", "old follow-up"],
        ["keep data"],
    )

    def run(ctx, current, step):
        calls.append((step.instruction, current.revision))
        if step.instruction == "obsolete":
            contexts.append(ctx)
            ctx.report_phase(phase)
            entered.set()
            assert ctx.cancel_event.wait(2)
            assert not ctx.is_execution_allowed()
            assert allow_exit.wait(2)
            return TaskOutcome(
                None,
                False,
                "task_cancelled",
                True,
                executed_actions=int(phase in {"acting", "verifying"}),
            )
        if step.instruction == "new follow-up":
            assert not contexts[0].is_execution_allowed()
            assert ctx.generation > contexts[0].generation
            assert current.constraints == ("keep data",)
            revised.set()
        return TaskOutcome(None, True, executed_actions=1)

    supervisor.start()
    try:
        handle = supervisor.submit_plan(plan, run, correlation_id="test")
        assert entered.wait(2)
        assert supervisor.registry.desktop_snapshot()[0]["plan_revision"] == 1
        ack = supervisor.modify_plan(
            handle.task_id, "replace_remaining", ["new follow-up"], expected_revision=1
        )
        assert ack["fence_confirmed"] is True
        assert ack["replanning"]
        assert "plan_revision" not in supervisor.registry.desktop_snapshot()[0]
        assert not contexts[0].is_execution_allowed()
        assert not revised.is_set()
        with pytest.raises(ValueError, match="unavailable"):
            supervisor.modify_plan(handle.task_id, "add_requirement", "extra")
        allow_exit.set()
        assert handle.wait(2).ok
        assert calls == [("completed setup", 1), ("obsolete", 1), ("new follow-up", 2)]
        snapshot = supervisor.inspect_plan(handle.task_id)
        assert snapshot["plan_revision"] == 2
        assert [step["step_id"] for step in snapshot["completed_steps"]] == ["s1", "s4"]
        assert snapshot["external_effects"][1]["executed_actions"] == int(
            phase in {"acting", "verifying"}
        )
        assert snapshot["external_effects"][1]["status"] == "possibly_committed"
        assert snapshot["modifications"][0]["replan_ms"] >= ack["fence_ms"]
        assert fences == [contexts[0].generation]
    finally:
        allow_exit.set()
        supervisor.shutdown()


def test_pause_preserves_verified_steps_and_releases_desktop() -> None:
    entered = threading.Event()
    release = threading.Event()
    contexts = []
    supervisor = AgentSupervisor()
    plan = TaskPlan.create("desktop", "desktop", "verified", ["first", "second"])

    def run(ctx, current, step):
        contexts.append(ctx)
        if step.instruction == "first":
            entered.set()
            assert release.wait(2)
            assert ctx.is_execution_allowed()
        else:
            assert step.instruction == "revised second"
            assert not contexts[0].is_execution_allowed()
            assert ctx.generation > contexts[0].generation
        return TaskOutcome(None, True)

    supervisor.start()
    try:
        handle = supervisor.submit_plan(plan, run, correlation_id="pause")
        assert entered.wait(2)
        assert supervisor.set_task_paused(handle.task_id, paused=True) == {"state": "pausing"}
        with pytest.raises(ValueError, match="only paused"):
            supervisor.set_task_paused(handle.task_id, paused=False)

        # A paused high-priority plan must be skipped by both scheduler paths.
        queued = supervisor.submit_plan(
            TaskPlan.create("queued", "desktop", "verified"), run, correlation_id="queued"
        )
        supervisor.modify_plan(queued.task_id, "priority", "high")
        assert supervisor.set_task_paused(queued.task_id, paused=True) == {"state": "paused"}
        other = supervisor.submit(lambda _: TaskOutcome(None, True))
        release.set()
        assert other.wait(2).ok
        assert supervisor.registry.get(handle.task_id)["state"] == "paused"
        assert not handle.done and not queued.done and len(contexts) == 1
        assert not contexts[0].is_execution_allowed()
        assert [step["instruction"] for step in plan.completed] == ["first"]

        supervisor.modify_plan(handle.task_id, "replace_remaining", ["revised second"])
        assert supervisor.set_task_paused(handle.task_id, paused=False) == {"state": "queued"}
        assert handle.wait(2).ok
        assert [step["instruction"] for step in plan.completed] == ["first", "revised second"]
        assert plan.paused_seconds > 0

        supervisor.emergency_stop("test")
        assert queued.wait(2).cancelled
        assert supervisor.registry.get(queued.task_id)["cancel_outcome"] == "cancelled_while_paused"
    finally:
        release.set()
        supervisor.shutdown()


def test_queued_modifications_priority_ambiguity_and_cancel() -> None:
    started = threading.Event()
    release = threading.Event()
    seen = []
    supervisor = AgentSupervisor()
    supervisor.start()
    try:

        def hold(ctx):
            started.set()
            assert release.wait(2)
            return TaskOutcome(None, True)

        blocker = supervisor.submit(hold)
        assert started.wait(2)
        plan = TaskPlan.create("desktop", "desktop", "verified", ["one", "two"], ["keep"])

        def run(ctx, current, step):
            seen.append((step.instruction, current.constraints))
            return TaskOutcome(None, True)

        handle = supervisor.submit_plan(plan, run, correlation_id="waiting")
        with pytest.raises(ValueError, match="ambiguous"):
            supervisor.modify_plan(None, "add_requirement", "official")
        supervisor.modify_plan(handle.task_id, "add_requirement", "official")
        with pytest.raises(ValueError, match="stale"):
            supervisor.modify_plan(handle.task_id, "priority", "high", expected_revision=1)
        supervisor.modify_plan(handle.task_id, "remove_step", "s2")
        supervisor.modify_plan(handle.task_id, "priority", "high")
        assert supervisor.registry.get(handle.task_id)["priority"] == "high"
        supervisor.modify_plan(handle.task_id, "change_constraints", ["keep", "beginner"])
        cancelled = supervisor.submit_plan(
            TaskPlan.create("cancel", "desktop", "verified"), run, correlation_id="cancel"
        )
        assert supervisor.cancel_task(cancelled.task_id).newly_requested
        assert cancelled.wait(1).cancelled
        release.set()
        assert blocker.wait(2).ok and handle.wait(2).ok
        assert seen == [("one", ("keep", "beginner"))]
        assert supervisor.inspect_plan(handle.task_id)["plan_revision"] == 5
    finally:
        release.set()
        supervisor.shutdown()


def test_revision_limit_and_immutable_verification() -> None:
    plan = TaskPlan.create("task", "desktop", "verified", constraints=["keep"])
    for _ in range(7):
        plan.apply(plan.propose("replace_remaining", ["new"]))
    with pytest.raises(ValueError, match="revision limit"):
        plan.propose("replace_remaining", ["again"])
    assert plan.verification == "verified"
    assert plan.constraints == ("keep",)


def test_failed_fence_never_resumes() -> None:
    entered = threading.Event()
    supervisor = AgentSupervisor(on_active_cancel=lambda *_: False)
    supervisor.start()

    def run(ctx, plan, step):
        entered.set()
        assert ctx.cancel_event.wait(2)
        return TaskOutcome(None, False, "task_cancelled", True)

    try:
        handle = supervisor.submit_plan(
            TaskPlan.create("task", "desktop", "verified"), run, correlation_id="test"
        )
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="fencing failed"):
            supervisor.modify_plan(handle.task_id, "replace_remaining", ["new"])
        assert not handle.wait(2).ok
        assert supervisor.inspect_plan(handle.task_id)["plan_revision"] == 1
    finally:
        supervisor.shutdown()


def test_service_control_endpoint_preserves_task_identity(tmp_path: Path, monkeypatch) -> None:
    entered = threading.Event()
    seen = []
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "unused",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )

    def run(req_id, instruction, *, ctx, **kwargs):
        seen.append((instruction, kwargs))
        if len(seen) == 1:
            entered.set()
            assert ctx.cancel_event.wait(2)
            return TaskOutcome(None, False, "task_cancelled", True)
        return TaskOutcome(None, True)

    monkeypatch.setattr(service, "_run_do_task", run)
    service.start()
    try:

        def request(op, payload):
            return send_agent_request(service._agent_socket, op, payload, timeout=2)

        submitted = request(
            "agent.submit",
            {
                "instruction": "Research Rust",
                "constraints": ["beginner friendly"],
                "wait_for_confirmation": True,
                "max_steps": 5,
            },
        )
        task_id = submitted["result"]["task_id"]
        assert entered.wait(2)
        assert not request(
            "agent.modify",
            {
                "task_id": task_id,
                "operation": "add_requirement",
                "value": "official",
                "wait_for_confirmation": False,
            },
        )["ok"]
        assert request(
            "agent.modify",
            {
                "operation": "add_requirement",
                "value": "official documentation",
                "expected_revision": 1,
            },
        )["ok"]
        until = time.monotonic() + 2
        while time.monotonic() < until:
            inspected = request("agent.plan", {"task_id": task_id})["result"]
            if inspected["state"] == "completed":
                break
            time.sleep(0.01)
        assert inspected["state"] == "completed"
        assert inspected["plan_revision"] == 2
        assert inspected["task_id"] == task_id
        assert "official documentation" in seen[-1][0]
        assert seen[-1][1]["wait_for_confirmation"] is True
        assert seen[-1][1]["max_steps"] == 5
    finally:
        service.stop_serving()


def test_removing_pending_step_preserves_running_step() -> None:
    started = threading.Event()
    release = threading.Event()
    seen = []
    supervisor = AgentSupervisor()
    supervisor.start()

    def run(ctx, current, step):
        seen.append(step.id)
        if step.id == "s1":
            started.set()
            assert release.wait(2)
            assert ctx.is_execution_allowed()
        return TaskOutcome(None, True)

    try:
        handle = supervisor.submit_plan(
            TaskPlan.create("task", "desktop", "verified", ["current", "remove", "keep"]),
            run,
            correlation_id="remove",
        )
        assert started.wait(2)
        ack = supervisor.modify_plan(handle.task_id, "remove_step", "s2")
        assert not ack["interrupted_active_step"]
        release.set()
        assert handle.wait(2).ok
        assert seen == ["s1", "s3"]
    finally:
        release.set()
        supervisor.shutdown()


def test_voice_natural_task_modification_intents() -> None:
    from skynet_agent.voice.listen import route_final
    from skynet_agent.voice.streaming import Speech

    intent = route_final(Speech("final", "restrict the results to official documentation"), None)
    assert intent is not None and intent.kind == "modify"
    assert intent.value == "current add_requirement restrict the results to official documentation"
    task = "a" * 32
    intent = route_final(Speech("final", f"modify task {task} to switch to workspace 2"), None)
    assert intent is not None and intent.kind == "modify"
    assert intent.value == f"{task} replace_remaining switch to workspace 2"
    for text, expected in [
        ("Add requirement keep the documents open", "add_requirement keep the documents open"),
        (
            "Change task constraints to use official sources",
            "change_constraints use official sources",
        ),
        ("Remove step s2", "remove_step s2"),
        ("Set task priority to high", "priority high"),
    ]:
        intent = route_final(Speech("final", text), None)
        assert intent is not None and intent.kind == "modify"
        assert intent.value == f"current {expected}"
