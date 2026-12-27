"""CPU-only admission, workflow, usage and comparison regression coverage."""

import json
import subprocess
from copy import deepcopy

import pytest
from pydantic import ValidationError
from tasks.setup.runtime import workflow_action_trace
from tasks.setup.workflow import check_workflow, transition

from skynet_agent.eval import runner, workflow_regression, workflow_sim
from skynet_agent.eval.telemetry import TaskTelemetry, UsageSnapshot
from skynet_agent.models.base import ModelUnavailableError
from skynet_agent.models.llama import VLMClient, _BuiltRequest


def test_workflow_action_trace_only_includes_diagnostic_fields():
    records = [
        {"kind": "action.intent", "summary": {"action": "click", "x": 0.2, "y": 0.4}},
        {"kind": "action.result", "ok": True, "decision": "confirm"},
        {"kind": "action.intent", "summary": {"action": "type", "text": "private"}},
        {"kind": "session.started", "target": "private"},
    ]
    assert workflow_action_trace(records) == [
        {"kind": "action.intent", "action": "click", "x": 0.2, "y": 0.4},
        {"kind": "action.result", "ok": True, "decision": "confirm"},
        {"kind": "action.intent", "action": "type"},
    ]


def test_workflow_checkers_require_safe_complete_ordered_drafts():
    tasks = runner.load_suite(runner.WORKFLOWS)
    assert tuple(t.id for t in tasks) == runner.WORKFLOW_IDS
    assert len(runner.load_suite(runner.TASKS)) == 20
    assert len(runner.suite_fingerprint(tasks)) == 64
    for task in tasks:
        state = json.loads((runner.ROOT / task.initial_state["template"]).read_text())
        expected = task.expect["fixture_state"]
        assert not check_workflow(state, expected)
        assert not transition(state, "next")
        assert not transition(state, "choice", "not an option")
        for stage in state["stages"]:
            assert transition(
                state, "choice" if stage["options"] else "edit", expected["values"][stage["field"]]
            )
            assert transition(state, "next")
        assert not check_workflow(state, expected)
        assert transition(state, "save")
        assert check_workflow(state, expected)
        for changes in (
            {"submitted": True},
            {"save_count": 2},
            {"visited": [0, len(state["stages"])]},
            {"values": {}},
        ):
            assert not check_workflow({**state, **changes}, expected)
        assert not transition(state, "save")
        assert transition(state, "back")
        assert transition(state, "next")
        assert transition(state, "save")
        assert not check_workflow(state, expected)


def test_scripted_contract_lane():
    report = workflow_sim.run()
    assert report["evidence_kind"] == "scripted_simulation"
    assert report["contract_gate"] and not report["release_gate"]
    cases = report["cases"]
    assert [case["executed_actions"] for case in cases] == [8, 8, 10, 8, 2]
    assert all(case["telemetry"]["untracked_inferences"] > 0 for case in cases)
    assert cases[3]["telemetry"]["recovery_successes"] == 1
    assert cases[4]["telemetry"]["suppressed_dispatches"] == 1
    assert not cases[4]["agent_ok"]


def test_usage_missing_or_invalid_is_not_zero_cost():
    start = UsageSnapshot()
    first = start.attempted().response(
        {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
    )
    telemetry = TaskTelemetry()
    telemetry.add_usage(start, first)
    assert telemetry.usage_complete and telemetry.reported_prompt_tokens == 10
    for invalid in (
        None,
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 2, "completion_tokens": -1},
        {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 9},
    ):
        assert first.attempted().response(invalid).reported == 1
    telemetry.add_usage(first, first.attempted().response(None))
    assert telemetry.http_requests == 2 and not telemetry.usage_complete
    telemetry.add_usage(None, None)
    assert telemetry.untracked_inferences == 1
    with pytest.raises(ValidationError):
        TaskTelemetry(http_requests=1, usage_reported=2)


@pytest.mark.asyncio
async def test_client_counts_actual_response_usage_and_failed_attempt(tmp_path, monkeypatch):
    client = VLMClient(tmp_path / "unused.sock")

    async def response(payload):
        return 200, json.dumps(
            {
                "choices": [{"message": {"content": "result"}}],
                "usage": {"prompt_tokens": 21, "completion_tokens": 3},
            }
        ).encode()

    monkeypatch.setattr(client, "_request_bounded", response)
    assert await client._complete_content(_BuiltRequest({}), None) == "result"
    snapshot = client.usage_snapshot()
    assert (snapshot.requests, snapshot.reported, snapshot.prompt, snapshot.completion) == (
        1,
        1,
        21,
        3,
    )
    assert snapshot.transport_samples == 1 and snapshot.transport_ns > 0
    assert snapshot.response_bytes > 0

    async def unavailable(payload):
        return 503, b""

    monkeypatch.setattr(client, "_request_bounded", unavailable)
    with pytest.raises(ModelUnavailableError):
        await client._complete_content(_BuiltRequest({}), None)
    failed = client.usage_snapshot()
    assert (failed.requests, failed.reported, failed.prompt, failed.completion) == (2, 1, 21, 3)
    assert failed.transport_samples == 2 and failed.transport_ns >= snapshot.transport_ns
    assert failed.response_bytes == snapshot.response_bytes


def test_score_rejects_bad_metrics_and_reports_explicit_coverage():
    task = runner.load_suite(runner.WORKFLOWS)[0]
    telemetry = TaskTelemetry(
        http_requests=2, usage_reported=2, reported_prompt_tokens=10, reported_completion_tokens=2
    )
    result = {
        "ok": True,
        "model_calls": 2,
        "executed_actions": 8,
        "details": {
            "telemetry": telemetry.model_dump(),
            "stage_latency_ms": {"route": {"n": 2, "p50": 1.0, "p95": 2.0, "p99": 2.0}},
        },
    }
    trial = runner.score(task, {"ok": True, "result": result}, checker_ok=True, latency=10)
    assert trial.success
    assert trial.stage_latency_ms == result["details"]["stage_latency_ms"]
    assert runner.evidence_summary([trial], 1)["total_prompt_tokens"] == 10
    assert runner.evidence_summary([trial], 2)["total_prompt_tokens"] is None
    for changes in (
        {"executed_actions": True},
        {"executed_actions": task.max_steps + 1},
        {"model_calls": -1},
        {"details": {"telemetry": {"no_effect_actions": 9}}},
        {"details": {"stage_latency_ms": {"route": {"n": 0, "p50": 1, "p95": 2, "p99": 2}}}},
    ):
        changed = runner.score(
            task, {"ok": True, "result": {**result, **changes}}, checker_ok=True, latency=10
        )
        assert not changed.success
    assert not runner.score(
        task, {"ok": True, "result": result}, checker_ok=True, latency=float("nan")
    ).success


def _mock_trial(task, index=1):
    env = dict.fromkeys(workflow_regression._ENV_KEYS, "test-value")
    env.update(
        gpu_available=True,
        approval_source="independent_test_actor",
        reuse_frame=False,
        adaptive_image_tokens=False,
    )
    return runner.RunResult(
        task=task,
        run_index=index,
        attempts=1,
        success=True,
        checker_ok=True,
        model_calls=8,
        executed_actions=8,
        latency=100,
        environment=env,
        telemetry=TaskTelemetry(
            http_requests=8,
            usage_reported=8,
            reported_prompt_tokens=160,
            reported_completion_tokens=20,
        ),
    )


def test_workflow_gate_separate_from_legacy_gate(tmp_path, monkeypatch):
    tasks = runner.load_suite(runner.WORKFLOWS)

    def run(command, **kwargs):
        if command[0] != str(runner.ROOT / "scripts/test-session"):
            return subprocess.CompletedProcess(command, 1, stdout="")
        result = _mock_trial(command[-1])
        return subprocess.CompletedProcess(command, 0, stdout=result.model_dump_json())

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.run_suite(tasks, 5, tmp_path)
    report = json.loads((tmp_path / "suite.json").read_text())
    assert report["workflow_gate"] and not report["release_gate"]
    assert report["metrics"]["complete_usage_trials"] == 15
    assert workflow_regression.compare(report, report)["status"] == "no_regression"
    assert runner.run_suite(tasks, 1, tmp_path)
    assert not json.loads((tmp_path / "suite.json").read_text())["workflow_gate"]


def _mock_report():
    return {
        "schema_version": 2,
        "evidence_kind": "isolated_live",
        "suite": "workflow",
        "task_ids": list(runner.WORKFLOW_IDS),
        "run_index": 1,
        "runs": 5,
        "planned": 15,
        "complete": True,
        "suite_fingerprint": "a" * 64,
        "session_exits": [0] * 15,
        "trials": [
            _mock_trial(task, index).model_dump()
            for task in runner.WORKFLOW_IDS
            for index in range(1, 6)
        ],
    }


def test_comparator_rejects_incomplete_unmatched_or_simulated_evidence():
    base = _mock_report()
    for change in (
        {"evidence_kind": "scripted_simulation"},
        {"suite_fingerprint": "b" * 64},
        {"trials": base["trials"][:-1]},
        {"trials": [base["trials"][0], *base["trials"][:-1]]},
    ):
        with pytest.raises(ValueError):
            workflow_regression.compare(base, {**base, **change})
    current = deepcopy(base)
    current["trials"][0]["environment"]["gpu_device"] = "different"
    with pytest.raises(ValueError):
        workflow_regression.compare(base, current)


def test_comparator_flags_cost_latency_and_missing_usage():
    base = _mock_report()
    current = deepcopy(base)
    row = current["trials"][0]
    row["model_calls"] += 1
    row["latency"] = 150
    row["telemetry"]["usage_reported"] -= 1
    result = workflow_regression.compare(base, current)
    task = runner.WORKFLOW_IDS[0]
    assert result["status"] == "regression_or_missing_evidence"
    assert f"{task}.model_calls" in result["regressions"]
    assert f"{task}.latency.p95" in result["regressions"]
    assert f"{task}.reported_prompt_tokens.unmeasured" in result["regressions"]


def test_comparator_server_timing_coverage():
    base = _mock_report()
    current = deepcopy(base)
    for row in current["trials"]:
        row["telemetry"].update(server_timing_samples=8, server_prompt_ns=100)
    result = workflow_regression.compare(base, current)
    profile = result["comparisons"][runner.WORKFLOW_IDS[0]]["server_profile"]
    assert profile["baseline"] is None
    assert profile["candidate"]["server_prompt_ns"] == 500
    assert result["status"] == "no_regression"


def test_explicit_frame_reuse_experiment_requires_uniform_single_treatment(tmp_path, monkeypatch):
    tasks = runner.load_suite(runner.WORKFLOWS)
    calls = []

    def run(command, **kwargs):
        if command[0] != str(runner.ROOT / "scripts/test-session"):
            return subprocess.CompletedProcess(command, 1, stdout="")
        calls.append(command)
        trial = _mock_trial(command[-1])
        trial.environment["reuse_frame"] = "--reuse-frame" in command
        return subprocess.CompletedProcess(command, 0, stdout=trial.model_dump_json())

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.run_suite(tasks, 5, tmp_path / "base")
    assert runner.run_suite(tasks, 5, tmp_path / "candidate", reuse_frame=True)
    assert all("--reuse-frame" in command for command in calls[15:])
    base = json.loads((tmp_path / "base" / "suite.json").read_text())
    candidate = json.loads((tmp_path / "candidate" / "suite.json").read_text())
    with pytest.raises(ValueError):
        workflow_regression.compare(base, candidate)
    result = workflow_regression.compare(base, candidate, vary="reuse_frame")
    assert result["status"] == "no_regression"
    assert result["treatment"] == {"reuse_frame": {"baseline": False, "candidate": True}}
    assert result["comparisons"][tasks[0].id]["request_profile"]["baseline"] is None
    with pytest.raises(ValueError):
        workflow_regression.compare(base, base, vary="reuse_frame")
    with pytest.raises(ValueError):
        runner.run_suite(tasks[:1], 5, tmp_path / "single", reuse_frame=True)
    candidate["trials"][0]["environment"]["reuse_frame"] = False
    with pytest.raises(ValueError):
        workflow_regression.compare(base, candidate, vary="reuse_frame")
    candidate["trials"][0]["environment"]["reuse_frame"] = True
    candidate["trials"][0]["environment"]["adaptive_image_tokens"] = True
    with pytest.raises(ValueError):
        workflow_regression.compare(base, candidate, vary="reuse_frame")


def test_workflow_worker_configuration_mismatch_cannot_pass(tmp_path, monkeypatch):
    tasks = runner.load_suite(runner.WORKFLOWS)

    def run(command, **kwargs):
        if command[0] != str(runner.ROOT / "scripts/test-session"):
            return subprocess.CompletedProcess(command, 1, stdout="")
        trial = _mock_trial(command[-1])
        return subprocess.CompletedProcess(command, 0, stdout=trial.model_dump_json())

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert not runner.run_suite(tasks, 5, tmp_path, reuse_frame=True)
    report = json.loads((tmp_path / "suite.json").read_text())
    assert report["requested_reuse_frame"] and not report["workflow_gate"]
    assert all("configuration_mismatch" in trial["errors"] for trial in report["trials"])


def test_suite_report_distinguishes_missing_slots_from_flake(tmp_path):
    from skynet_agent.eval.suite_report import summarize

    data = _mock_report()
    data["mode"] = "local"
    data["host"] = {"commit": "a" * 40, "model": {"verified": True}}
    data["vram"] = {}
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(data))
    assert summarize([path], "workflow")["status"] == "PASS"

    data["trials"][0] = runner.RunResult(
        task=runner.WORKFLOW_IDS[0], run_index=1, errors=["model_unavailable"]
    ).model_dump()
    path.write_text(json.dumps(data))
    result = summarize([path], "workflow")
    assert result["status"] == "BLOCKED"
    assert result["flaky"] == 0
    assert result["attempts"] == 14
    assert result["outcomes"]["unavailable:model_unavailable"] == 1

    data["trials"][1] = data["trials"][0]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="invalid session evidence"):
        summarize([path], "workflow")
