"""Live nested Wayland desktop with a controlled blocked model response."""

import json
import time

from skynet_agent.service import send_agent_request


def run(paths, env, entered, release, wait_until, hyprctl_json):
    def request(op, payload=None):
        response = send_agent_request(paths["agent_sock"], op, payload or {}, timeout=5)
        assert response["ok"], response
        return response["result"]

    def dispatch_count():
        count = 0
        for name in ("journal.jsonl.1", "journal.jsonl"):
            path = paths["journal_dir"] / name
            if path.exists():
                count += sum(
                    json.loads(line).get("kind") == "action.dispatch"
                    for line in path.read_text().splitlines()
                    if line
                )
        return count

    baseline = dispatch_count()
    task = request(
        "agent.submit",
        {
            "instruction": "Prepare the workspace and interact with the fixture",
            "steps": ["switch to workspace 1", "click the filter button", "switch to workspace 3"],
            "wait_for_confirmation": True,
        },
    )
    task_id = task["task_id"]
    assert entered.wait(10), "controlled inference was not reached"
    before = request("agent.plan", {"task_id": task_id})
    assert len(before["completed_steps"]) == 1, before
    assert dispatch_count() == baseline + 1
    start = time.monotonic_ns()
    ack = request(
        "agent.modify",
        {
            "task_id": task_id,
            "expected_revision": 1,
            "operation": "replace_remaining",
            "value": ["switch to workspace 2"],
        },
    )
    ack_ms = (time.monotonic_ns() - start) / 1e6
    assert ack["fence_confirmed"] is True, ack
    release.set()
    wait_until(
        lambda: (
            request("agent.task_status", {"task_id": task_id})["state"]
            in {"completed", "failed", "cancelled"}
        ),
        timeout=10,
        label="revised plan",
    )
    after = request("agent.plan", {"task_id": task_id})
    status = request("agent.task_status", {"task_id": task_id})
    assert status["state"] == "completed", (status, after)
    assert after["plan_revision"] == 2
    assert after["completed_steps"][0] == before["completed_steps"][0]
    assert len(after["completed_steps"]) == 2
    assert dispatch_count() == baseline + 2
    assert hyprctl_json(["activeworkspace"])["id"] == 2
    return {
        "evidence_kind": "live nested Wayland, verified journal and workspace, controlled model",
        "before": before,
        "ack": ack,
        "after": after,
        "task_status": status,
        "metrics": {
            "acknowledgement_ms": round(ack_ms, 3),
            "fencing_ms": ack["fence_ms"],
            "replanning_ms": after["modifications"][0]["replan_ms"],
            "verified_completed_steps_reused": 1,
            "unnecessary_repeated_actions": 0,
            "obsolete_actions_dispatched": 0,
            "actual_daemon_dispatches": 2,
            "task_completion_rate": 1.0,
            "constraint_adherence": 1.0,
        },
    }
