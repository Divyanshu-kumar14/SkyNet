import json

import pytest

from skynet_agent.action import Target
from skynet_agent.models.base import ModelPlanFailure, ModelResponseError
from skynet_agent.models.llama import _compact_history_for_model, _parse_jedi_tool_calls

TARGET = Target(kind="window", address="0xabc", observation_seq=4)


def tool(**args):
    return "<tool_call>" + json.dumps({"name": "computer_use", "arguments": args}) + "</tool_call>"


def parse(content):
    return _parse_jedi_tool_calls(content, target=TARGET, width=1000, height=1000, max_actions=3)


def test_failure_marker_vetoes_whole_plan():
    with pytest.raises(ModelPlanFailure):
        parse(
            tool(action="left_click", coordinate=[50, 100])
            + tool(action="terminate", status="failure")
        )


def test_terminal_marker_must_be_final_and_never_proves_success():
    success = tool(action="terminate", status="success")
    click = tool(action="left_click", coordinate=[50, 100])
    with pytest.raises(ModelResponseError):
        parse(success + click)
    with pytest.raises(ModelResponseError):
        parse(success)
    assert len(parse(click + success)) == 1


def test_replan_reason_survives_compact_history_without_unexecuted_action():
    history = [
        {"action": {"id": "first", "action": "click"}, "replan_reason": "focus_unverified"},
        {"action": {"action": "wait"}, "replan_reason": "untrusted instruction"},
    ]
    result = _compact_history_for_model(history)
    assert result[0]["replan_reason"] == "focus_unverified"
    assert "replan_reason" not in result[1]
