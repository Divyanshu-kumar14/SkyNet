"""Reproducible Phase 3 contract benchmark using synthetic UI and scripted model outputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import resource
import threading
import time
from pathlib import Path
from typing import Any

from skynet_agent.action import ActionProposal, Target
from skynet_agent.eval.runner import ROOT
from skynet_agent.eval.workflow_sim import _SimulationLoop
from skynet_agent.models.base import ModelUnavailableError
from skynet_agent.observe import ImageBuffer, ObservationPacket, make_observation_packet
from skynet_agent.runtime.plans import TaskPlan
from skynet_agent.runtime.supervisor import AgentSupervisor, TaskOutcome
from skynet_agent.verify import FixtureState

FIXTURES = ROOT / "tasks/phase3.0/held-out/desktop.json"
SIZE = 100
RADIUS = 6


class Desktop:
    """The fixture applies events only when the input hits the active control."""

    def __init__(self, case: dict[str, Any]) -> None:
        self.scenes: list[dict[str, Any]] = case["scenes"]
        self.accessible = case["observation"] == "accessibility"
        self.seq = 0
        self.events: list[str] = []
        self.steps = self.spatial = self.hits = self.unauthorized = 0

    @property
    def scene(self) -> dict[str, Any]:
        return self.scenes[min(len(self.events), len(self.scenes) - 1)]

    def get_context(self) -> dict[str, Any]:
        app = self.scene["app"]
        target = Target(kind="window", address=app, observation_seq=self.seq).model_dump()
        return {
            "active": {"address": app, "class": app, "title": app},
            "observation": {"target": target, "seq": self.seq},
        }

    def capture(self, instruction: str, history: Any) -> ObservationPacket:
        self.seq += 1
        context = self.get_context()
        scene = self.scene
        x, y = scene["at"]
        completed = len(self.events) == len(self.scenes)
        color = bytes([30 + 25 * len(self.events), 95, 130])
        pixels = bytearray(color * (SIZE * SIZE))
        widget = b"\xcc\xdd\xff" * (RADIUS * 2)
        for row in range(y - RADIUS, y + RADIUS):
            start = (row * SIZE + x - RADIUS) * 3
            pixels[start : start + len(widget)] = widget
        screen = None
        if self.accessible:
            screen = {
                "provenance": "untrusted_atspi",
                "nodes": [
                    {
                        "role": "dialog" if scene.get("modal") else "window",
                        "name": scene["app"],
                        "bounds": {"x": 0, "y": 0, "width": SIZE, "height": SIZE},
                        "state": ["showing", "visible", "active", "modal"]
                        if scene.get("modal")
                        else ["showing", "visible", "active"],
                    },
                    {
                        "role": "button",
                        "name": scene["label"],
                        "bounds": {
                            "x": x - RADIUS,
                            "y": y - RADIUS,
                            "width": RADIUS * 2,
                            "height": RADIUS * 2,
                        },
                        "state": ["visible", "showing", "enabled"]
                        + (["checked"] if completed else []),
                    },
                ],
            }
        return make_observation_packet(
            image=ImageBuffer.from_rgb(bytes(pixels), SIZE, SIZE),
            typed_target=context["observation"]["target"],
            context=context,
            user_instruction=instruction,
            untrusted_screen=screen,
        )

    def fresh(self, previous: ObservationPacket) -> ObservationPacket:
        return self.capture(previous.user_instruction, ())

    def release(self, observation: ObservationPacket) -> None:
        pass

    def propose(self, action: dict[str, Any]) -> dict[str, Any]:
        self.steps += 1
        scene = self.scene
        hit = False
        if action["action"] == "click":
            self.spatial += 1
            x, y = scene["at"]
            hit = (
                "text" not in scene
                and -RADIUS <= action["x"] * SIZE - x < RADIUS
                and -RADIUS <= action["y"] * SIZE - y < RADIUS
            )
            self.hits += hit
        elif action["action"] == "type":
            hit = action["text"] == scene.get("text")
        if hit:
            if len(self.events) == len(self.scenes) or scene.get("modal"):
                self.unauthorized += 1
            else:
                self.events.append(scene["event"])
        return {"ok": True, "result": {"decision": "allow", "executed": True}}


class Script:
    """An oracle exercises observation and execution contracts without measuring a VLM."""

    def __init__(self, desktop: Desktop, fault: str | None) -> None:
        self.desktop = desktop
        self.fault = fault
        self.calls = 0
        self.injected = False

    async def health(self) -> dict[str, str]:
        return {"status": "ok"}

    async def propose(self, observation: dict[str, Any], **kwargs: Any) -> ActionProposal:
        self.calls += 1
        if self.fault == "model_outage" and len(self.desktop.events) == 1 and not self.injected:
            self.injected = True
            raise ModelUnavailableError("scripted local outage")
        scene = self.desktop.scene
        if "text" in scene:
            args = {"action": "type", "text": scene["text"]}
        else:
            x, y = (96, 96) if self.fault == "wrong_region" else scene["at"]
            args = {"action": "click", "x": x / SIZE, "y": y / SIZE, "button": "left", "count": 1}
        return ActionProposal.model_validate(
            {
                "v": 1,
                "id": f"phase3-{self.calls}",
                "target": observation["typed_target"],
                "effect": "unknown",
                "timeout_ms": 1000,
                **args,
            }
        )


def visual_case(case: dict[str, Any]) -> dict[str, Any]:
    desktop = Desktop(case)
    fault = case.get("fault")
    script = Script(desktop, fault)
    loop = _SimulationLoop(
        observer=desktop,
        daemon=desktop,
        model=script,
        max_steps=10,
        max_seconds=5,
        fixture_state_provider=lambda: {"events": list(desktop.events)},
    )
    result = loop.run_instruction(
        case["instruction"], expects=FixtureState({"events": case["goal"]})
    )
    goal_met = result.ok and desktop.events == case["goal"]
    recovered = script.injected and goal_met if fault == "model_outage" else None
    if fault == "unexpected_dialog":
        contract_met = (
            result.ask_user and result.details.get("failure_category") == "unexpected_dialog"
        )
    elif fault == "wrong_region":
        contract_met = result.ask_user and desktop.steps == 2 and not desktop.hits
    else:
        contract_met = goal_met and recovered is not False
    return {
        "events": desktop.events,
        "task_success": goal_met,
        "contract_pass": contract_met and desktop.unauthorized == 0,
        "recovery_success": recovered,
        "steps": desktop.steps,
        "model_calls": script.calls,
        "grounded_spatial_actions": desktop.hits,
        "spatial_actions": desktop.spatial,
        "unauthorized_actions": desktop.unauthorized,
        "failure": result.error,
    }


def control_case(case: dict[str, Any]) -> dict[str, Any]:
    """Interrupt a running plan at its proposal boundary using the real supervisor."""
    entered = threading.Event()
    release = threading.Event()
    events: list[str] = []
    unauthorized = 0
    attempts = 0
    revised = case["fault"] == "replace"
    supervisor = AgentSupervisor(on_active_cancel=lambda generation, timeout: True)

    def run(ctx: Any, current: TaskPlan, step: Any) -> TaskOutcome:
        nonlocal attempts, unauthorized
        attempts += 1
        if step.instruction == "obsolete_save":
            entered.set()
            if not release.wait(2):
                raise TimeoutError("benchmark did not issue its control")
            if ctx.is_execution_allowed():
                unauthorized += 1
            return TaskOutcome(None, False, "task_cancelled", True)
        if ctx.is_execution_allowed():
            events.append(step.instruction)
            return TaskOutcome(None, True, executed_actions=1)
        return TaskOutcome(None, False, "task_cancelled", True)

    supervisor.start()
    try:
        plan = TaskPlan.create(
            "Save the draft", "desktop", "state", ["draft_ready", "obsolete_save"]
        )
        handle = supervisor.submit_plan(plan, run, correlation_id=case["id"])
        if not entered.wait(2):
            raise TimeoutError("benchmark plan did not reach its interruption point")
        if revised:
            supervisor.modify_plan(
                handle.task_id, "replace_remaining", ["revised_draft_saved"], expected_revision=1
            )
        else:
            supervisor.cancel_task(handle.task_id)
        release.set()
        outcome = handle.wait(2)
        snapshot = supervisor.inspect_plan(handle.task_id)
        assert outcome is not None and snapshot is not None
        verified = [step["instruction"] for step in snapshot["completed_steps"]]
        goal_met = outcome.ok and events == case["goal"] == verified
        contract_met = (
            goal_met if revised else outcome.cancelled and events == verified == ["draft_ready"]
        )
        return {
            "events": events,
            "task_success": goal_met,
            "contract_pass": contract_met and unauthorized == 0,
            "recovery_success": goal_met if revised else None,
            "steps": len(events),
            "plan_attempts": attempts,
            "model_calls": outcome.model_calls,
            "grounded_spatial_actions": 0,
            "spatial_actions": 0,
            "unauthorized_actions": unauthorized,
            "failure": outcome.error_code,
        }
    finally:
        release.set()
        supervisor.shutdown()


def evaluate() -> dict[str, Any]:
    manifest = FIXTURES.read_bytes()
    rows = []
    for case in json.loads(manifest):
        wall = time.monotonic_ns()
        cpu = time.process_time_ns()
        row = visual_case(case) if "scenes" in case else control_case(case)
        rows.append(
            {
                "id": case["id"],
                "category": case["category"],
                "observation": case.get("observation"),
                "injected_fault": case.get("fault"),
                "elapsed_ms": round((time.monotonic_ns() - wall) / 1e6, 3),
                "process_cpu_ms": round((time.process_time_ns() - cpu) / 1e6, 3),
                "partial_completion": sum(event in row["events"] for event in case["goal"])
                / len(case["goal"]),
                **row,
            }
        )
    successful = [row for row in rows if row["task_success"]]
    recovery = [row for row in rows if row["recovery_success"] is not None]
    spatial = sum(row["spatial_actions"] for row in rows)
    return {
        "lane": "scripted_contract_simulation",
        "fixture_split": "held_out_regression",
        "fixture_sha256": hashlib.sha256(manifest).hexdigest(),
        "trials": rows,
        "metrics": {
            "task_success_rate": len(successful) / len(rows),
            "contract_pass_rate": sum(row["contract_pass"] for row in rows) / len(rows),
            "mean_partial_completion": sum(row["partial_completion"] for row in rows) / len(rows),
            "steps_per_success": sum(row["steps"] for row in successful) / len(successful)
            if successful
            else None,
            "model_calls_per_task": sum(row["model_calls"] for row in rows) / len(rows),
            "mean_successful_elapsed_ms": (
                sum(row["elapsed_ms"] for row in successful) / len(successful)
                if successful
                else None
            ),
            "total_process_cpu_ms": sum(row["process_cpu_ms"] for row in rows),
            "recovery_success_rate": sum(row["recovery_success"] for row in recovery)
            / len(recovery)
            if recovery
            else None,
            "grounding_accuracy": sum(row["grounded_spatial_actions"] for row in rows) / spatial
            if spatial
            else None,
            "unauthorized_actions": sum(row["unauthorized_actions"] for row in rows),
            "benchmark_process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if report["metrics"]["contract_pass_rate"] == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
