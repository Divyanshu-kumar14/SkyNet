"""Socket-free checks for task-local memory and prompt projection."""

import json

import pytest

from skynet_agent.action import ActionProposal, Target
from skynet_agent.memory import TaskMemory
from skynet_agent.models.llama import VLMClient, _compact_history_for_model
from skynet_agent.observe import ImageBuffer

TARGET = Target(kind="window", address="0xabc", observation_seq=4)


def gesture(**changes):
    return ActionProposal.model_validate(
        {
            "v": 1,
            "id": "click",
            "action": "click",
            "target": TARGET.model_dump(),
            "effect": "unknown",
            "x": 0.2,
            "y": 0.5,
            "button": "left",
            "count": 1,
            "timeout_ms": 1500,
        }
        | changes
    )


def failure_entry(**extra):
    return {
        "action": {"id": "a1", "target_seq": 4, "action": "click", "x": 0.2, "y": 0.5},
        "result": {"decision": "allow", "executed": True},
        "verification": "mismatch",
        "status_hint": "no_state_change",
    } | extra


def test_only_observed_failures_suppress_dispatch_and_new_scene_clears_them():
    seed = failure_entry()
    memory = TaskMemory([seed, seed])
    proposal = gesture()
    assert memory.repeated_failure(proposal) == 0
    assert "x" in seed["action"]  # caller input is not mutated
    assert memory.history[0]["context_scope"] == "previous_scene"
    assert "x" not in memory.history[0]["action"]
    memory.append(failure_entry())
    assert memory.record_outcome(proposal, stalled=True, approved=False) == 0
    assert memory.repeated_failure(proposal) == 0
    memory.record_outcome(proposal, stalled=True, approved=False)
    assert memory.repeated_failure(proposal) == 2
    # Distinct gestures remain eligible even at the same point.
    for different in (
        gesture(button="right"),
        gesture(count=2),
        gesture(x=0.2001),
    ):
        assert memory.repeated_failure(different) == 0
    memory.new_scene()
    assert memory.repeated_failure(proposal) == 0
    assert memory.history[-1]["verification"] == "mismatch"
    assert "x" not in memory.history[-1]["action"]
    assert "status_hint" not in memory.history[-1]


def test_approval_retry_preserved_but_second_ineffective_approval_stops():
    memory = TaskMemory()
    proposal = gesture()
    assert memory.record_outcome(proposal, stalled=True, approved=True) == 0
    assert memory.repeated_failure(proposal) == 0
    assert memory.record_outcome(proposal, stalled=True, approved=True) == 2


def test_alternating_failure_guard_does_not_block_distinct_gesture():
    memory = TaskMemory()
    a, b = gesture(), gesture(y=0.6)
    for proposal in (a, b, a):
        memory.record_outcome(proposal, stalled=True, approved=False)
    assert memory.repeated_failure(b) == 3
    assert memory.repeated_failure(gesture(y=0.7)) == 0
    memory.record_outcome(b, stalled=False, approved=False)
    assert memory.repeated_failure(a) == 0


@pytest.mark.parametrize(
    "action,fields",
    [("type", {"text": "private"}), ("key", {"keys": ["A"]}), ("wait", {"ms": 500})],
)
def test_redacted_nonspatial_actions_are_never_suppressed(action, fields):
    memory = TaskMemory()
    proposal = ActionProposal.model_validate(
        {
            "v": 1,
            "id": "step",
            "action": action,
            "target": TARGET.model_dump(),
            "effect": "unknown",
            "timeout_ms": 1500,
        }
        | fields
    )
    for _ in range(4):
        memory.record_outcome(proposal, stalled=True, approved=False)
    assert memory.repeated_failure(proposal) == 0


def test_history_remains_bounded_across_seed_and_new_actions():
    memory = TaskMemory([failure_entry(event_id=i) for i in range(40)])
    for i in range(32):
        memory.append(failure_entry(event_id=40 + i))
    assert len(memory.history) == 32
    assert memory.history[0]["event_id"] == 40
    assert memory.history[-1]["event_id"] == 71


def test_compaction_keeps_scope_and_outcome_but_discards_payload_and_reason():
    raw = failure_entry(
        reason="PRIVATE_FIXTURE_VALUE",
        result={"decision": "allow", "executed": True, "approval": True, "raw": "PRIVATE_RESULT"},
    )
    raw["action"].update({"text": "PRIVATE_TEXT", "parameters": {"password": "PRIVATE_PASSWORD"}})
    old = raw | {"context_scope": "previous_scene"}
    result = _compact_history_for_model([old, raw, raw], coord_width=1000, coord_height=1000)
    assert result[0]["context_scope"] == "previous_scene"
    assert "coordinate" not in result[0]["action"]
    assert "status_hint" not in result[0]
    assert result[1]["action"]["coordinate"] == [200, 500]
    assert result[1]["repeat_count"] == 2
    assert result[1]["result"]["approval"] is True
    assert "PRIVATE" not in json.dumps(result)
    assert len(json.dumps(result, separators=(",", ":"))) < len(
        json.dumps([old, raw, raw], separators=(",", ":"))
    )


def test_coalescing_does_not_merge_progress_or_distinct_gestures():
    raw = failure_entry()
    progress = raw | {"verification": "in_progress", "status_hint": None}
    other = failure_entry()
    other["action"]["button"] = "right"
    result = _compact_history_for_model([progress, progress, raw, other])
    assert len(result) == 4
    assert all("repeat_count" not in item for item in result)
    flood = [
        failure_entry() | {"replan_reason": "screen_changed" if i % 2 else "focus_unverified"}
        for i in range(32)
    ]
    assert len(_compact_history_for_model(flood)) == 16


@pytest.mark.parametrize("convention", ["qwen3-vl", "jedi-3b-1080p", "gui-owl-1.5"])
def test_every_vlm_prompt_uses_bounded_payload_free_history(convention):
    client = VLMClient("/tmp/unused.sock", prompt_convention=convention)
    obs = {
        "typed_target": TARGET.model_dump(),
        "image": ImageBuffer.from_rgb(bytes(56 * 56 * 3), 56, 56),
    }
    history = [
        {
            "action": {"action": "type", "text": "PRIVATE_TEXT", "keys": ["PRIVATE_KEYS"]},
            "result": {"decision": "allow", "executed": True, "raw": "PRIVATE_RESULT"},
            "reason": "PRIVATE_REASON",
            "verification": "in_progress",
        },
        {"event": "model_proposal_rejected"},
        {"event": "stale_observation"},
    ]
    request = client._build_request(obs, "Continue", history, {"type": "object"})
    prompt = json.dumps(request.payload["messages"])
    assert "PRIVATE_" not in prompt
    assert "model_proposal_rejected" in prompt
    assert "stale_observation" in prompt
    assert "in_progress" in prompt


def test_owl_scene_reset_clears_action_lines_without_resetting_pointer():
    client = VLMClient("/tmp/unused.sock", prompt_convention="gui-owl-1.5")
    client.commit_jedi_state(target=TARGET, pointer=(0.2, 0.5), action_line="Click previous field")
    assert client._owl_action_history
    client.forget_scene_history()
    assert not client._owl_action_history
    assert client._remembered_jedi_pointer(TARGET) == (0.2, 0.5)
