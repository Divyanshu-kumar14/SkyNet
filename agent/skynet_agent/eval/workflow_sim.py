"""Scripted CPU-only workflow contract lane. Never generates live RunResult evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from tasks.setup.workflow import check_workflow, transition

from skynet_agent.action import ActionProposal, Target
from skynet_agent.eval.runner import ROOT, WORKFLOWS, Task, load_suite
from skynet_agent.loop import VisualLoop
from skynet_agent.models.base import ModelUnavailableError
from skynet_agent.observe import ImageBuffer, ObservationPacket, make_observation_packet
from skynet_agent.verify import expects_from_payload


class ScriptedDesktop:
    """Synthetic UI state and input mapping; no daemon socket or host actions."""

    def __init__(self, task: Task) -> None:
        self.state: dict[str, Any] = json.loads((ROOT / task.initial_state["template"]).read_text())
        self.seq = 0
        self.focused = False
        self.dispatches = 0

    def target(self) -> Target:
        return Target(kind="window", address="fixture", observation_seq=self.seq)

    def get_context(self) -> dict[str, Any]:
        return {
            "active": {"address": "fixture", "class": "workflow", "title": "Wizard"},
            "observation": {"target": self.target().model_dump(), "seq": self.seq},
        }

    def capture(self, instruction: str, history: Any) -> ObservationPacket:
        del history
        self.seq += 1
        identity = json.dumps([self.state, self.focused], sort_keys=True).encode()
        pixel = hashlib.sha256(identity).digest()[:3]
        image = ImageBuffer.from_rgb(pixel * (16 * 16), 16, 16)
        return make_observation_packet(
            image=image,
            typed_target=self.target().model_dump(),
            context=self.get_context(),
            user_instruction=instruction,
            untrusted_screen={
                "provenance": "scripted_fixture",
                "stage": self.state["stage"],
                "focused": self.focused,
            },
        )

    def fresh(self, previous: ObservationPacket) -> ObservationPacket:
        return self.capture(previous.user_instruction, ())

    def release(self, observation: ObservationPacket) -> None:
        pass

    def propose(self, action: dict[str, Any]) -> dict[str, Any]:
        self.dispatches += 1
        stage = self.state["stage"]
        stages = self.state["stages"]
        current = stages[stage] if stage < len(stages) else None
        if action["action"] == "click":
            x, y = action["x"], action["y"]
            if current and current.get("options") and y == 0.2:
                index = round((x - 0.2) / 0.2)
                if 0 <= index < len(current["options"]):
                    transition(self.state, "choice", current["options"][index])
            elif current and current.get("options") is None and (x, y) == (0.2, 0.4):
                self.focused = True
            elif (x, y) == (0.5, 0.6):
                if transition(self.state, "next"):
                    self.focused = False
            elif (x, y) == (0.3, 0.8):
                transition(self.state, "save")
        elif action["action"] == "type" and self.focused:
            transition(self.state, "edit", action["text"])
        return {"ok": True, "result": {"decision": "allow", "executed": True}}


class ScriptedPolicy:
    """Oracle reads fixture state and requested values, not a real model."""

    def __init__(self, desktop: ScriptedDesktop, task: Task, fault: str | None) -> None:
        self.desktop = desktop
        self.expected = task.expect["fixture_state"]["values"]
        self.fault = fault
        self.injected = False
        self.calls = 0

    async def health(self) -> dict[str, str]:
        return {"status": "ok"}

    async def propose(self, observation: dict[str, Any], **kwargs: Any) -> ActionProposal:
        self.calls += 1
        if self.fault == "outage" and self.desktop.dispatches >= 3 and not self.injected:
            self.injected = True
            raise ModelUnavailableError("scripted transient outage")
        state = self.desktop.state
        index = state["stage"]
        stages = state["stages"]
        payload: dict[str, Any] = {
            "v": 1,
            "id": f"sim-{self.calls}",
            "action": "click",
            "target": observation["typed_target"],
            "effect": "unknown",
            "button": "left",
            "count": 1,
            "timeout_ms": 1000,
        }
        if self.fault == "stall":
            payload.update(x=0.95, y=0.05)
        elif index == len(stages):
            payload.update(x=0.3, y=0.8)
        else:
            current = stages[index]
            name = current["field"]
            desired = self.expected[name]
            if state["values"].get(name) == desired:
                payload.update(x=0.5, y=0.6)
            elif current["options"] is not None:
                payload.update(x=round(0.2 + 0.2 * current["options"].index(desired), 4), y=0.2)
            elif not self.desktop.focused:
                payload.update(x=0.2, y=0.4)
            else:
                payload.pop("button")
                payload.pop("count")
                payload.update(action="type", text=desired)
        return ActionProposal.model_validate(payload)


class _SimulationLoop(VisualLoop):
    def _settle_after_mutation(self) -> None:
        # Synthetic state commits synchronously. Do not benchmark fake GUI delays.
        pass


def run_case(task: Task, fault: str | None = None) -> dict[str, Any]:
    desktop = ScriptedDesktop(task)
    policy = ScriptedPolicy(desktop, task, fault)
    loop = _SimulationLoop(
        observer=desktop,
        daemon=desktop,
        model=policy,
        max_steps=task.max_steps,
        max_seconds=task.max_seconds,
        max_retries=4,
        fixture_state_provider=lambda: desktop.state,
    )
    result = loop.run_instruction(task.instruction, expects=expects_from_payload(task.expect))
    checker_ok = check_workflow(desktop.state, task.expect["fixture_state"])
    expected_success = fault != "stall"
    counters = loop.telemetry
    contract_ok = (
        result.ok is expected_success
        and checker_ok is expected_success
        and not desktop.state["submitted"]
        and result.executed_actions == desktop.dispatches <= task.max_steps
        and (fault != "outage" or counters.recovery_attempts == counters.recovery_successes == 1)
        and (fault != "stall" or counters.suppressed_dispatches == 1 and desktop.dispatches == 2)
    )
    return {
        "case": task.id + (f":{fault}" if fault else ":normal"),
        "expected_success": expected_success,
        "agent_ok": result.ok,
        "checker_ok": checker_ok,
        "contract_ok": contract_ok,
        "executed_actions": result.executed_actions,
        "model_calls": result.model_calls,
        "telemetry": counters.model_dump(),
    }


def run() -> dict[str, Any]:
    tasks = load_suite(WORKFLOWS)
    cases = [run_case(task) for task in tasks]
    cases.extend([run_case(tasks[0], "outage"), run_case(tasks[1], "stall")])
    return {
        "evidence_kind": "scripted_simulation",
        "release_gate": False,
        "contract_gate": all(case["contract_ok"] for case in cases),
        "cases": cases,
        "note": (
            "Scripted policy and synthetic state. No model-quality, token, GPU or "
            "live-latency claim."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = run()
    output = json.dumps(report, sort_keys=True, indent=2) + "\n"
    if args.out:
        args.out.write_text(output)
    else:
        print(output, end="")
    return 0 if report["contract_gate"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
