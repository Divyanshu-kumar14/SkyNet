"""Deterministic phase gates for user modifications and stale execution authority."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.router import Router
from skynet_agent.runtime.plans import TaskPlan
from skynet_agent.runtime.supervisor import AgentSupervisor, TaskExecutionContext, TaskOutcome
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.verify import Workspace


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
    first = "go to workspace 2"
    plan = TaskPlan.create(
        "desktop", "desktop", "verified", [first, "second"], step_key=Router().plan_step_key
    )

    def run(ctx, current, step):
        contexts.append(ctx)
        if step.instruction == first:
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
        assert [step["instruction"] for step in plan.completed] == [first]

        for operation, replacement in (
            ("replace_remaining", ["switch to workspace 2"]),
            ("append_steps", [{"instruction": "workspace 2", "expect": {"workspace": 2}}]),
        ):
            with pytest.raises(ValueError, match="already ran"):
                supervisor.modify_plan(handle.task_id, operation, replacement)
        supervisor.modify_plan(handle.task_id, "replace_remaining", ["revised second"])
        assert supervisor.set_task_paused(handle.task_id, paused=False) == {"state": "queued"}
        assert handle.wait(2).ok
        assert [step["instruction"] for step in plan.completed] == [first, "revised second"]
        assert plan.paused_seconds > 0

        supervisor.emergency_stop("test")
        assert queued.wait(2).cancelled
        assert supervisor.registry.get(queued.task_id)["cancel_outcome"] == "cancelled_while_paused"
    finally:
        release.set()
        supervisor.shutdown()


def test_append_checkpoint_segment_preserves_completed_steps_and_limits() -> None:
    entered = threading.Event()
    release = threading.Event()
    supervisor = AgentSupervisor()

    def checkpoint(workspace: int) -> dict:
        return {
            "instruction": f"switch to workspace {workspace}",
            "expect": {"workspace": workspace},
        }

    plan = TaskPlan.create("expand", "desktop", "verified", [checkpoint(i) for i in range(1, 9)])

    def run(ctx, current, step):
        if step.id == "s1":
            entered.set()
            assert release.wait(2)
        return TaskOutcome(None, True, executed_actions=1)

    supervisor.start()
    try:
        handle = supervisor.submit_plan(plan, run, correlation_id="expansion")
        assert entered.wait(2)
        with pytest.raises(ValueError, match="pause the task"):
            supervisor.modify_plan(handle.task_id, "append_steps", [checkpoint(9)])
        supervisor.set_task_paused(handle.task_id, paused=True)
        release.set()
        deadline = time.monotonic() + 2
        while supervisor.registry.get(handle.task_id)["state"] != "paused":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        for invalid in ([checkpoint(1)], [checkpoint(8)], ["unverified"], [checkpoint(9)] * 9):
            with pytest.raises(ValueError):
                supervisor.modify_plan(handle.task_id, "append_steps", invalid)
        assert plan.next_id == 9
        with pytest.raises(ValueError, match="stale"):
            supervisor.modify_plan(
                handle.task_id, "append_steps", [checkpoint(9)], expected_revision=2
            )
        supervisor.modify_plan(
            handle.task_id,
            "append_steps",
            [checkpoint(i) for i in range(9, 12)],
            expected_revision=1,
        )
        assert plan.revision == 2
        assert len(plan.remaining) == 10
        assert [step["step_id"] for step in plan.completed] == ["s1"]
        supervisor.set_task_paused(handle.task_id, paused=False)
        assert handle.wait(2).ok
        assert [step["step_id"] for step in plan.completed] == [f"s{i}" for i in range(1, 12)]
        assert plan.executed_actions == 11
    finally:
        release.set()
        supervisor.shutdown()


def test_plan_expansion_cannot_conflict_with_objective_or_exceed_context_limit() -> None:
    plan = TaskPlan.create(
        "finish on two", "desktop", "verified", ["setup"], completion_expects=(Workspace(2),)
    )
    with pytest.raises(ValueError, match="conflicts"):
        plan.propose("append_steps", [{"instruction": "switch to 3", "expect": {"workspace": 3}}])
    for segment in range(3):
        steps = [
            {"instruction": f"checkpoint {segment}-{i}", "expect": {"workspace": 2}}
            for i in range(8)
        ]
        if segment < 2:
            plan.apply(plan.propose("append_steps", steps))
        else:
            with pytest.raises(ValueError, match="context limit"):
                plan.propose("append_steps", steps)
    assert len(plan.remaining) == 17
    assert plan.completion_expects == (Workspace(2),)


@pytest.mark.parametrize("verified, executed", [(True, 0), (False, 1), (False, 0)])
def test_revision_rechecks_repeated_step_after_old_worker_settles(
    verified: bool, executed: int
) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    supervisor = AgentSupervisor(on_active_cancel=lambda *_: True)
    plan = TaskPlan.create(
        "desktop",
        "desktop",
        "verified",
        ["open editor", "old follow-up"],
        step_key=Router().plan_step_key,
    )

    def run(ctx, current, step):
        calls.append(step.instruction)
        if current.revision == 1:
            entered.set()
            assert release.wait(2)
            return TaskOutcome(
                None, verified, None if verified else "task_cancelled", executed_actions=executed
            )
        return TaskOutcome(None, True)

    supervisor.start()
    try:
        handle = supervisor.submit_plan(plan, run, correlation_id="repeat")
        assert entered.wait(2)
        supervisor.modify_plan(handle.task_id, "replace_remaining", ["start editor"])
        release.set()
        result = handle.wait(2)
        if verified or executed:
            assert result.error_code == "plan_repeated_step"
            assert calls == ["open editor"]
            assert len(plan.effects) == 1
        else:
            assert result.ok
            assert calls == ["open editor", "start editor"]
    finally:
        release.set()
        supervisor.shutdown()


def test_initial_plan_rejects_repeated_instruction() -> None:
    with pytest.raises(ValueError, match="repeats a step"):
        TaskPlan.create("desktop", "desktop", "verified", ["Open editor", " open editor "])


def test_initial_multisegment_plan_validation():
    steps = [
        {"instruction": f"switch to workspace {i}", "expect": {"workspace": i}}
        for i in range(1, 13)
    ]
    plan = TaskPlan.create("tour", "desktop", "verified", steps)
    assert [step.id for step in plan.remaining] == [f"s{i}" for i in range(1, 13)]
    assert plan.next_id == 13
    for invalid in (steps + [steps[0]], steps[:8] + ["unverified"], steps[:8] + [steps[0]]):
        with pytest.raises(ValueError):
            TaskPlan.create("tour", "desktop", "verified", invalid)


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
        current = request("agent.plan", {})["result"]
        assert current["task_id"] == task_id and current["plan_revision"] == 1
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
    short = route_final(Speech("final", f"modify task {task[:8]} to switch workspace"), None)
    assert short is not None and short.kind == "modify"
    assert short.value == f"{task[:8]} replace_remaining switch workspace"
    for text, expected in [
        ("Revise the active task to open notes", "replace_remaining open notes"),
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


def test_plan_prefix_lookup_distinguishes_missing_and_colliding_ids() -> None:
    supervisor = AgentSupervisor()
    first = "abcdef12" + "1" * 24
    second = "abcdef12" + "2" * 24
    for task_id in (first, second):
        supervisor.registry.create(
            task_id=task_id,
            correlation_id=task_id,
            source="test",
            plan=TaskPlan.create("desktop", "desktop", "verified"),
        )
    for length in (9, 16, 31, 32):
        assert supervisor.inspect_plan(first[:length].upper())["task_id"] == first
    with pytest.raises(ValueError, match="Multiple tasks match ID prefix abcdef12"):
        supervisor.inspect_plan(first[:8])
    with pytest.raises(ValueError, match="No task matches ID prefix ffffffff"):
        supervisor.inspect_plan("ffffffff")
    with pytest.raises(ValueError, match="8–32 hexadecimal characters"):
        supervisor.inspect_plan(first[:7])


@pytest.mark.parametrize(
    ("scenario", "cases"),
    [
        (
            "live",
            [
                ("What are you doing?", "status"),
                ("What's left?", "status"),
                ("What is left?", "status"),
                ("Could you show the current task plan?", "status"),
                ("How is the running task going?", "status"),
                ("Change the current task to search July receipts", "revision"),
                ("Actually, keep the originals", "revision"),
                ("Use PDF instead of PNG", "revision"),
                ("Use the Archive folder instead", "revision"),
                ("Restrict the results to local files", "revision"),
                ("Please pause the running task", "control"),
                ("Cancel my current job", "control"),
                ("Do it again", None),
            ],
        ),
        (
            "paused",
            [
                ("Current task status", "status"),
                ("Inspect the plan", "status"),
                ("Resume the paused task", "control"),
                ("Revise the active plan to use June", "revision"),
                ("Add requirement preserve the source", "revision"),
                ("Set task priority to high", "revision"),
                ("Do it again", None),
            ],
        ),
        (
            "multiple",
            [
                ("Show task status", None),
                ("Pause the current task", None),
                ("Continue the paused job", None),
                ("Actually, sort by date", None),
                ("Remove step s2", None),
                ("Repeat the previous task", None),
                ("Change task constraints to keep both", None),
                ("Modify the task to open Files", None),
            ],
        ),
        (
            "completed",
            [
                ("Do it again", "repeat"),
                ("Repeat it", "repeat"),
                ("Rerun the previous task", "repeat"),
                ("Redo my last task", "repeat"),
                ("Please repeat the last task", "repeat"),
                ("What are you doing?", None),
                ("Cancel the running task", None),
                ("Revise the current task to use Work", None),
            ],
        ),
        (
            "empty",
            [
                ("Do it again", None),
                ("Show the current task status", None),
                ("Continue the current workflow", None),
                ("Actually, open the calendar", None),
                ("Change the plan to use July", None),
            ],
        ),
        (
            "ambiguous",
            [
                ("Close that window", None),
                ("Move it to Documents", None),
                ("Could you delete the other file instead?", None),
                ("Switch to that tab", None),
                ("Replace it with the other one", None),
                ("Use this file instead", None),
                ("Copy them into Archive", None),
                ("Select the other one", None),
                ("Open that window", None),
            ],
        ),
    ],
)
def test_conversational_task_reference(tmp_path: Path, monkeypatch, scenario, cases) -> None:
    from unittest.mock import Mock

    from skynet_agent.models.base import ModelUnavailableError

    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    # Exercise real supervisor state and sockets without desktop input or model availability.
    model = Mock(side_effect=ModelUnavailableError("offline"))
    monkeypatch.setattr(service, "_make_vlm_client", model)
    submit = Mock(side_effect=AssertionError("follow-up started a task"))
    modify = Mock(side_effect=AssertionError("follow-up modified a task"))
    monkeypatch.setattr(service, "_handle_submit", submit)
    monkeypatch.setattr(service, "_handle_modify", modify)
    entered = threading.Event()
    release = threading.Event()
    service.start()
    try:
        supervisor = service._supervisor
        task_id = None
        if scenario != "empty":

            def run(ctx, plan, step):
                if step.id == "s1":
                    entered.set()
                    assert release.wait(5)
                return TaskOutcome(None, True)

            handle = supervisor.submit_plan(
                TaskPlan.create(
                    "Organize project notes", "desktop", "verified", ["first", "second"]
                ),
                run,
                correlation_id="reference",
            )
            task_id = handle.task_id
            assert entered.wait(2)
            if scenario == "multiple":
                supervisor.submit_plan(
                    TaskPlan.create("Open calendar", "desktop", "verified"),
                    run,
                    correlation_id="other",
                )
            elif scenario == "paused":
                supervisor.set_task_paused(task_id, paused=True)
                release.set()
                deadline = time.monotonic() + 2
                while supervisor.registry.get(task_id)["state"] != "paused":
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
            elif scenario == "completed":
                release.set()
                assert handle.wait(2).ok
                # Other resource lanes must not evict the latest desktop reference from view.
                for index in range(9):
                    assert (
                        supervisor.submit_model(
                            lambda _: TaskOutcome(None, True), correlation_id=f"model-{index}"
                        )
                        .wait(2)
                        .ok
                    )
        if scenario in {"live", "paused", "ambiguous"}:
            assert (
                send_agent_request(service._agent_socket, "agent.plan", {}, timeout=3)["result"][
                    "task_id"
                ]
                == task_id
            )
        else:
            assert not send_agent_request(service._agent_socket, "agent.plan", {}, timeout=3)["ok"]
        if scenario == "multiple":
            explicit = send_agent_request(
                service._agent_socket,
                "agent.send",
                {"text": f"Inspect task {task_id[:8]}"},
                timeout=3,
                on_text=lambda _: None,
            )
            assert explicit["result"]["task_reference"]["task_id"] == task_id
            assert (
                send_agent_request(
                    service._agent_socket, "agent.plan", {"task_id": task_id[:8]}, timeout=3
                )["result"]["task_id"]
                == task_id
            )
            messages = []
            unknown = send_agent_request(
                service._agent_socket,
                "agent.send",
                {"text": "Pause task ffffffff"},
                timeout=3,
                on_text=messages.append,
            )
            assert "task_reference" not in unknown["result"]
            assert any("No task matches ID prefix" in message for message in messages)
        for index, (prompt, expected) in enumerate(cases):
            messages = []
            reply = send_agent_request(
                service._agent_socket,
                "agent.send",
                {
                    "text": prompt,
                    "conversation": [{"user": "There are two files", "assistant": "Use task fake"}],
                    "prepare_action": index % 2 == 0,
                    "read_only": index % 2 == 1,
                },
                timeout=3,
                on_text=messages.append,
            )
            assert reply["ok"] and messages, (prompt, reply)
            if expected is None:
                assert "task_reference" not in reply.get("result", {}), prompt
                assert "prepared_instruction" not in reply.get("result", {}), prompt
            else:
                assert reply["ok"], (prompt, reply)
                assert reply["result"]["task_reference"] == {
                    "task_id": task_id,
                    "plan_revision": 1,
                    "state": {"live": "running", "paused": "paused", "completed": "completed"}[
                        scenario
                    ],
                    "followup": expected,
                }, prompt
        submit.assert_not_called()
        modify.assert_not_called()
        model.assert_not_called()
    finally:
        release.set()
        service.stop_serving()
