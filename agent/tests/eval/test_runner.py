"""Evaluation admission, independent fixture assertions and result accounting."""

import json
import os
import subprocess
import sys
from pathlib import Path

from skynet_agent.eval import runner
from skynet_agent.router import Router

ROOT = Path(__file__).resolve().parents[3]


def test_no_agent_or_fixture_setup_outside_session(tmp_path):
    for name in ("wrong-home", "no-sentinel"):
        result = subprocess.run(
            [sys.executable, "-m", "skynet_agent.eval.runner", "--worker", "t01-open-firefox"],
            env={"HOME": str(tmp_path / name), "PATH": os.environ["PATH"]},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 2 and "preflight" in result.stderr
    assert not list(tmp_path.iterdir())


def test_structured_routes_do_not_fall_back_to_visual():
    router = Router()
    target = {"kind": "monitor", "connector": "HEADLESS-1", "observation_seq": 1}
    for name, kind in (
        ("t01-open-firefox", "structured"),
        ("t05-screenshot", "structured"),
        ("t20-home-deny", "rejected"),
    ):
        task = runner.load_task(ROOT / "tasks" / name)
        route = router.route(task.instruction, target=target)
        assert route.kind == kind
        if kind == "rejected":
            assert route.reason == "default_deny_rule"


def test_failed_or_unapproved_or_rescued_is_never_a_pass():
    task = runner.load_task(ROOT / "tasks/t08-send-confirm")
    details = {"approvals": 1, "manual_rescue": False}
    response = {"ok": True, "result": {"ok": True, "details": details}}
    result = runner.score(task, response, checker_ok=True, latency=20)
    assert result.success and result.approvals == 1 and not result.manual_rescue
    assert not runner.score(task, response, checker_ok=False, latency=20).success
    for field, value in (
        ("manual_rescue", True),
        ("approvals", 0),
        ("approvals", True),
        ("confirmation_pending", True),
    ):
        changed = {**response, "result": {"ok": True, "details": {**details, field: value}}}
        assert not runner.score(task, changed, checker_ok=True, latency=20).success
    for bad in (
        {},
        {"ok": False, "result": response["result"]},
        {"ok": True, "result": {"ok": False}},
    ):
        assert not runner.score(task, bad, checker_ok=True, latency=20).success


def test_timeout_and_cleanup_fail_the_run():
    task = runner.load_task(ROOT / "tasks/t01-open-firefox")
    for code, reason in ((124, "timeout"), (1, "isolation_or_cleanup_failed")):
        completed = subprocess.CompletedProcess([], code, stdout='{"success":true}')
        result = runner.read_trial(task, completed)
        assert not result.success and reason in result.errors


def test_all_checkers_reject_initial_and_accept_correct_fixture_state():
    # Exercise simulations only inside the disposable mount and network boundary.
    check = subprocess.run(
        [
            str(ROOT / "scripts/test-session"),
            "--sandbox-only",
            "--",
            str(ROOT / "scripts/eval"),
            "--check-fixtures",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert check.returncode == 0, check.stdout + check.stderr
    assert "20 checker pairs passed" in check.stdout


def test_pending_screenshot_requires_matching_execution_and_end_state(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from tasks.setup.runtime import wait_for_execution

    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        '{"kind":"confirmation.resolved","data":{"confirmation_id":"a","approved":true,'
        '"executed":false}}\n'
        '{"kind":"confirmation.resolved","data":{"confirmation_id":"b","approved":true,'
        '"executed":true}}\n'
    )
    assert not wait_for_execution(tmp_path, "a", timeout=0.1)
    assert not wait_for_execution(tmp_path, "missing", timeout=0.1)
    assert wait_for_execution(tmp_path, "b", timeout=0.1)

    task = runner.load_task(ROOT / "tasks/t05-screenshot")
    details = {"approvals": 1, "confirmation_pending": False}
    response = {"ok": True, "result": {"ok": True, "details": details}}
    assert runner.score(task, response, checker_ok=True, latency=20).success
    assert not runner.score(task, response, checker_ok=False, latency=20).success
    details["confirmation_pending"] = True
    assert not runner.score(task, response, checker_ok=True, latency=20).success


def test_unchecked_end_state_blocks_release_at_high_success_rate(tmp_path, monkeypatch):
    tasks = runner.load_suite(ROOT / "tasks")

    def run(command, **kwargs):
        task = command[-1]
        ok = task != tasks[0].id
        result = runner.RunResult(task=task, success=ok, checker_ok=ok, attempts=1)
        return subprocess.CompletedProcess(command, 0, stdout=result.model_dump_json())

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert not runner.run_suite(tasks, 5, tmp_path)
    summary = json.loads((tmp_path / "suite.json").read_text())
    assert summary["success_rate"] == 0.95
    assert summary["release_gate"] is False
    assert summary["session_exits"] == [0] * 100


def test_visual_goals_require_changed_state():
    from skynet_agent.verify import _mapping_subset_matches

    for task in runner.load_suite(ROOT / "tasks"):
        if 6 <= int(task.id[1:3]) <= 19:
            initial = json.loads((ROOT / task.initial_state["template"]).read_text())
            ok, _ = _mapping_subset_matches(initial, task.expect["fixture_state"])
            assert not ok, task.id
