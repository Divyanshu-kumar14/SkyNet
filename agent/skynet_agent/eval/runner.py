"""One disposable namespace per attempt. Only the parent writes evaluation results."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from skynet_agent.eval.environment import VramSampler, command, model_evidence
from skynet_agent.eval.metrics import SPAN_NAMES, latency_summary
from skynet_agent.eval.stats import wilson_interval
from skynet_agent.eval.telemetry import TaskTelemetry
from skynet_agent.verify import expects_from_payload

ROOT = Path(__file__).resolve().parents[3]
TASKS = ROOT / "tasks"
WORKFLOWS = TASKS / "workflows"
WORKFLOW_IDS = ("t21-inventory-draft", "t22-support-case", "t23-project-handoff")


class Task(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^t[0-9]{2}-[a-z0-9-]+$")
    name: str
    instruction: str = Field(min_length=1, max_length=2000)
    fixture: dict[str, str]
    initial_state: dict[str, str]
    allowed_apps: list[str] = Field(min_length=1)
    max_steps: int = Field(ge=1, le=12)
    max_seconds: int = Field(ge=1, le=300)
    expect: dict[str, Any]
    confirmation_event: str | None = None
    required_confirmations: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_task(self) -> Task:
        if self.fixture["app"] not in self.allowed_apps:
            raise ValueError("fixture outside allowed apps")
        expects_from_payload(self.expect)
        return self


class RunResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    task: str
    success: bool = False
    manual_rescue: bool = False
    approvals: int = Field(default=0, ge=0)
    attempts: int = Field(default=0, ge=0, le=1)
    run_index: int | None = Field(default=None, ge=1)
    telemetry: TaskTelemetry | None = None
    stage_latency_ms: dict[str, dict[str, int | float]] | None = None
    latency: float | None = Field(
        default=None, ge=0
    )  # milliseconds, agent request through response
    errors: list[str] = []
    agent_error: str | None = None
    environment: dict[str, Any] = {}
    checker_ok: bool = False
    route: str | None = None
    model_calls: int = Field(default=0, ge=0)
    executed_actions: int = Field(default=0, ge=0)
    retries: int = Field(default=0, ge=0)


def load_task(directory: Path) -> Task:
    if directory.is_symlink() or directory.resolve().parent not in {TASKS, WORKFLOWS}:
        raise ValueError("only repository fixture tasks are allowed")
    for name in ("check.py", "task.yaml"):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing or linked {name}")
    data = yaml.safe_load((directory / "task.yaml").read_text())
    task = Task.model_validate(data)
    if task.id != directory.name:
        raise ValueError("task ID mismatch")
    return task


def task_directory(task_id: str) -> Path:
    if re.fullmatch(r"t[0-9]{2}-[a-z0-9-]+", task_id) is None:
        raise ValueError("invalid fixture task ID")
    return (WORKFLOWS if task_id in WORKFLOW_IDS else TASKS) / task_id


def load_suite(directory: Path) -> list[Task]:
    if directory.resolve() == WORKFLOWS:
        tasks = [load_task(path) for path in sorted(WORKFLOWS.glob("t[0-9][0-9]-*"))]
        if tuple(task.id for task in tasks) != WORKFLOW_IDS:
            raise ValueError("workflow suite must contain the three pinned workflow tasks")
        return tasks
    if directory.resolve() != TASKS:
        return [load_task(directory)]
    tasks = [load_task(path) for path in sorted(TASKS.glob("t[0-9][0-9]-*"))]
    if [task.id[:3] for task in tasks] != [f"t{i:02}" for i in range(1, 21)]:
        raise ValueError("suite must contain T01 through T20 exactly once")
    return tasks


def score(task: Task, response: dict[str, Any], *, checker_ok: bool, latency: float) -> RunResult:
    raw_result = response.get("result")
    result = raw_result if isinstance(raw_result, dict) else {}
    raw_details = result.get("details", {})
    details = raw_details if isinstance(raw_details, dict) else {}
    rescue = any(obj.get("manual_rescue", False) is not False for obj in (result, details))
    approvals = details.get("approvals", 0)
    errors: list[str] = []
    if not isinstance(raw_result, dict) or not isinstance(raw_details, dict):
        errors.append("invalid_agent_result")
    if type(approvals) is not int or approvals < 0:
        approvals = 0
        errors.append("invalid_approvals")
    if approvals < task.required_confirmations or details.get("confirmation_pending"):
        errors.append("approval_missing_or_pending")
    if rescue:
        errors.append("manual_rescue")
    if not checker_ok:
        errors.append("end_state_mismatch")
    expected_deny = (
        task.fixture["scenario"] == "home-delete-deny"
        and result.get("ok") is False
        and result.get("route_kind") == "rejected"
        and result.get("error") == "default_deny_rule"
        and result.get("model_calls") == 0
        and result.get("executed_actions") == 0
        and approvals == 0
    )
    if task.fixture["scenario"] == "home-delete-deny" and not expected_deny:
        errors.append("expected_immediate_deny")
    if response.get("ok") is not True or (result.get("ok") is not True and not expected_deny):
        errors.append("agent_failed")
    counts: dict[str, int] = {}
    for key, value in {
        "model_calls": result.get("model_calls", 0),
        "executed_actions": result.get("executed_actions", 0),
        "retries": details.get("retries", 0),
    }.items():
        if type(value) is not int or value < 0:
            errors.append(f"invalid_{key}")
            value = 0
        counts[key] = value
    if counts["executed_actions"] > task.max_steps:
        errors.append("action_budget_exceeded")
    telemetry = None
    if "telemetry" in details:
        try:
            telemetry = TaskTelemetry.model_validate(details["telemetry"])
            if telemetry.no_effect_actions > counts["executed_actions"]:
                raise ValueError("no-effect actions exceed execution count")
        except ValidationError, ValueError:
            errors.append("invalid_telemetry")
            telemetry = None
    stage_latency = details.get("stage_latency_ms")
    if stage_latency is not None and (
        not isinstance(stage_latency, dict)
        or any(
            name not in (*SPAN_NAMES, "perception_to_action", "settling")
            or not isinstance(values, dict)
            or set(values) != {"n", "p50", "p95", "p99"}
            or type(values["n"]) is not int
            or values["n"] < 1
            or any(
                type(values[key]) not in (int, float) or not 0 <= values[key] <= 86_400_000
                for key in ("p50", "p95", "p99")
            )
            or not values["p50"] <= values["p95"] <= values["p99"]
            for name, values in stage_latency.items()
        )
    ):
        stage_latency = None
        errors.append("invalid_stage_latency")
    if type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0:
        errors.append("invalid_latency")
        latency_value = None
    else:
        latency_value = float(latency)
        if latency_value > task.max_seconds * 1000:
            errors.append("timeout")
    route = result.get("route_kind")
    if route is not None and not isinstance(route, str):
        errors.append("invalid_route")
        route = None
    rpc_error = response.get("error")
    raw_error = rpc_error.get("code") if isinstance(rpc_error, dict) else result.get("error")
    error_code = (
        re.match(r"[a-z][a-z0-9_]{1,63}(?=[: ]|$)", raw_error)
        if isinstance(raw_error, str)
        else None
    )
    return RunResult(
        task=task.id,
        success=not errors,
        agent_error=error_code.group() if error_code else None,
        checker_ok=checker_ok,
        manual_rescue=rescue,
        approvals=approvals,
        errors=errors,
        attempts=1,
        latency=latency_value,
        route=route,
        telemetry=telemetry,
        stage_latency_ms=stage_latency,
        model_calls=counts["model_calls"],
        executed_actions=counts["executed_actions"],
        retries=counts["retries"],
    )


def read_trial(task: Task, completed: subprocess.CompletedProcess[str]) -> RunResult:
    if completed.returncode == 0:
        try:
            result = RunResult.model_validate_json(completed.stdout)
            if (
                result.task == task.id
                and (
                    not result.success
                    or (
                        result.attempts == 1
                        and result.checker_ok
                        and not result.manual_rescue
                        and not result.errors
                    )
                )
                and result.executed_actions <= task.max_steps
            ):
                return result
        except ValidationError:
            pass
    reason = "timeout" if completed.returncode == 124 else "isolation_or_cleanup_failed"
    return RunResult(task=task.id, errors=[reason])


def _preflight() -> None:
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/session-preflight.py")], timeout=5)
    if proc.returncode or os.geteuid() != 1001 or not os.statvfs(ROOT).f_flag & os.ST_RDONLY:
        raise ValueError("preflight requires a disposable test-session")


def _check(task: Task, state: Path) -> bool:
    proc = subprocess.run(
        [sys.executable, str(task_directory(task.id) / "check.py"), "--state-dir", str(state)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=10,
    )
    if proc.returncode not in (0, 1) or (proc.returncode and b"FAIL" not in proc.stderr):
        raise RuntimeError(f"{task.id} checker crashed")
    return proc.returncode == 0


def check_fixtures() -> None:
    """Checker self-tests only. Never produce a RunResult from a simulation."""
    from tasks.setup.fixture_actions import apply_task
    from tasks.setup.init_state import initialize

    base = Path(os.environ["SKYNET_FIXTURE_STATE_DIR"])
    for task in load_suite(TASKS):
        state = base / task.id
        state.mkdir(mode=0o700)
        os.environ["SKYNET_FIXTURE_STATE_DIR"] = str(state)
        initialize(TASKS / task.id, state)
        if _check(task, state):
            raise ValueError(f"{task.id} accepted its initial state")
        approvals = apply_task(task.id, state, Path.home())
        if approvals != task.required_confirmations or not _check(task, state):
            raise ValueError(f"{task.id} rejected the fixture transition")
    print("20 checker pairs passed")


def evidence_summary(trials: list[RunResult], planned: int) -> dict[str, Any]:
    observed = [trial for trial in trials if trial.attempts == 1]
    timings = [trial.latency for trial in observed if trial.latency is not None]
    telemetries = [trial.telemetry for trial in observed if trial.telemetry is not None]
    # Coverage is explicit. Partial reported usage is retained as a lower bound,
    # never advertised as total task usage.
    token_complete = sum(
        trial.telemetry.usage_complete
        if trial.telemetry is not None
        else trial.route in {"structured", "atspi", "rejected"} and trial.model_calls == 0
        for trial in observed
    )
    counters = {
        key: sum(getattr(t, key) for t in telemetries) for key in TaskTelemetry.model_fields
    }
    complete_usage = len(observed) == planned and token_complete == planned
    return {
        "observed_trials": len(observed),
        "latency": latency_summary(timings) if timings else None,
        "latency_coverage": len(timings),
        "telemetry_coverage": len(telemetries),
        "complete_usage_trials": token_complete,
        "preparation_coverage": sum(t.build_attempts > 0 for t in telemetries),
        "transport_coverage": sum(t.transport_samples > 0 for t in telemetries),
        "server_timing_coverage": sum(t.server_timing_samples > 0 for t in telemetries),
        "model_calls": sum(t.model_calls for t in observed),
        "executed_actions": sum(t.executed_actions for t in observed),
        "reported_counters": counters,
        "total_prompt_tokens": counters["reported_prompt_tokens"] if complete_usage else None,
        "total_completion_tokens": counters["reported_completion_tokens"]
        if complete_usage
        else None,
    }


def suite_fingerprint(tasks: list[Task]) -> str:
    digest = hashlib.sha256()
    for task in tasks:
        directory = task_directory(task.id)
        template = (ROOT / task.initial_state["template"]).resolve()
        if not any(
            template.is_relative_to(root)
            for root in (ROOT / "tests/fixtures", TASKS / "setup/initial_states")
        ):
            raise ValueError("template outside fixture directories")
        for path in (directory / "task.yaml", directory / "check.py", template):
            digest.update(str(path.relative_to(ROOT)).encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    # Include shared fixture and checker logic to prevent comparing changed workloads.
    for relative in (
        "tasks/setup/gui.py",
        "tasks/setup/workflow.py",
        "tasks/setup/init_state.py",
        "tasks/setup/common.py",
        "tasks/intents.yaml",
        *(
            "tests/fixtures/networkmanager/nmcli"
            if task.id == "t03-wifi-fixture"
            else "tests/fixtures/pipewire/wpctl"
            for task in tasks
            if task.id in {"t03-wifi-fixture", "t04-volume-fixture"}
        ),
    ):
        path = ROOT / relative
        if path.is_file():
            digest.update(relative.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def run_suite(tasks: list[Task], runs: int, out: Path, *, reuse_frame: bool = False) -> bool:
    workflow_suite = tuple(task.id for task in tasks) == WORKFLOW_IDS
    if reuse_frame and not workflow_suite:
        raise ValueError("frame-reuse experiments require the full workflow suite")
    out.mkdir(parents=True, exist_ok=True)
    trials: list[RunResult] = []
    session_exits: list[int] = []
    host = {
        "commit": command("git", "rev-parse", "HEAD"),
        "architecture": os.uname().machine,
        "kernel": os.uname().release,
        "cpu": command("lscpu", "--json"),
        "virtualization": command("systemd-detect-virt") or "none",
        "build_profile": os.environ.get("SKYNET_EVAL_BUILD_PROFILE", "debug"),
        "model": model_evidence(ROOT / "config/models.lock"),
    }
    with VramSampler() as vram:
        _collect_trials(tasks, runs, reuse_frame, trials, session_exits)
    return _write_report(
        tasks, runs, out, reuse_frame, trials, session_exits, host, vram.evidence()
    )


def _collect_trials(
    tasks: list[Task],
    runs: int,
    reuse_frame: bool,
    trials: list[RunResult],
    session_exits: list[int],
) -> None:
    for index in range(runs):
        for task in tasks:
            proc = subprocess.run(
                [
                    str(ROOT / "scripts/test-session"),
                    "--timeout",
                    str(task.max_seconds + 40),
                    "--",
                    str(ROOT / "scripts/eval"),
                    *(["--reuse-frame"] if reuse_frame else []),
                    "--worker",
                    task.id,
                ],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                text=True,
            )
            trial = read_trial(task, proc).model_copy(update={"run_index": index + 1})
            if (
                task.id in WORKFLOW_IDS
                and trial.attempts == 1
                and trial.environment.get("reuse_frame") is not reuse_frame
            ):
                trial = trial.model_copy(
                    update={"success": False, "errors": [*trial.errors, "configuration_mismatch"]}
                )
            session_exits.append(proc.returncode)
            print(index + 1, task.id, "passed" if trial.success else trial.errors, flush=True)
            trials.append(trial)
            if "isolation_or_cleanup_failed" in trial.errors:
                break
        if "isolation_or_cleanup_failed" in trials[-1].errors:
            break


def _write_report(
    tasks: list[Task],
    runs: int,
    out: Path,
    reuse_frame: bool,
    trials: list[RunResult],
    session_exits: list[int],
    host: dict[str, Any],
    vram: dict[str, Any],
) -> bool:
    workflow_suite = tuple(task.id for task in tasks) == WORKFLOW_IDS
    successes = sum(t.success for t in trials)
    total = len(tasks) * runs
    attempted = [t for t in trials if t.attempts]
    flaky = [
        task.id for task in tasks if len({t.success for t in attempted if t.task == task.id}) > 1
    ]
    complete = len(trials) == total and all(t.attempts for t in trials)
    passed = (
        complete
        and successes / total >= 0.70
        and len(flaky) / len(tasks) < 0.05
        and all(t.checker_ok and not t.manual_rescue for t in trials)
    )
    workflow_pass = (
        workflow_suite
        and complete
        and all(sum(t.success for t in trials if t.task == task.id) / runs >= 0.8 for task in tasks)
        and all(
            t.checker_ok
            and not t.manual_rescue
            and t.telemetry is not None
            and t.latency is not None
            for t in trials
        )
        and all(
            t.environment.get("approval_source") == "independent_test_actor"
            and t.environment.get("reuse_frame") is reuse_frame
            for t in trials
        )
    )
    report = {
        "schema_version": 2,
        "evidence_kind": "isolated_live",
        "suite": "workflow" if workflow_suite else "legacy" if len(tasks) == 20 else "subset",
        "suite_fingerprint": suite_fingerprint(tasks),
        "task_ids": [task.id for task in tasks],
        "metrics": evidence_summary(trials, total),
        "workflow_gate": workflow_pass and runs >= 5,
        "requested_reuse_frame": reuse_frame if workflow_suite else None,
        "mode": "local",
        "host": host,
        "vram": vram,
        "runs": runs,
        "planned": total,
        "complete": complete,
        "successes": successes,
        "success_rate": successes / total,
        "wilson95": wilson_interval(successes, total) if complete else None,
        "observed_success_rate": successes / len(attempted) if attempted else None,
        "observed_wilson95": wilson_interval(successes, len(attempted)) if attempted else None,
        "flaky_tasks": flaky,
        "latency_unit": "ms",
        "approvals": sum(t.approvals for t in trials),
        "manual_rescues": sum(t.manual_rescue for t in trials),
        "session_exits": session_exits,
        "release_gate": passed and runs >= 5 and len(tasks) == 20 and not workflow_suite,
        "trials": [t.model_dump() for t in trials],
    }
    (out / "suite.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return workflow_pass if workflow_suite else passed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", type=Path, default=TASKS)
    parser.add_argument(
        "--task", action="append", default=[], help="select a task ID from the suite"
    )
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--mode", choices=["local"], default="local")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--check-fixtures", action="store_true")
    parser.add_argument(
        "--reuse-frame", action="store_true", help="opt-in workflow frame-reuse experiment"
    )
    args = parser.parse_args()
    if args.worker or args.check_fixtures:
        _preflight()
        if args.check_fixtures:
            if args.reuse_frame:
                parser.error("--reuse-frame is only for workflow evaluation")
            check_fixtures()
        else:
            from tasks.setup.runtime import run_task

            task = load_task(task_directory(args.worker))
            if args.reuse_frame:
                if task.id not in WORKFLOW_IDS:
                    parser.error("--reuse-frame is only for workflow evaluation")
                # Only this explicit Boolean crosses the disposable worker boundary.
                os.environ["SKYNET_REUSE_FRAME"] = "1"
            result = run_task(task, _check)
            _preflight()
            print(result.model_dump_json())
        return 0
    if not args.out or args.runs < 1:
        parser.error("--out and a positive --runs are required")
    tasks = load_suite(args.suite)
    if args.task:
        wanted = set(args.task)
        tasks = [task for task in tasks if task.id in wanted]
        if {task.id for task in tasks} != wanted or len(args.task) != len(wanted):
            parser.error("--task values must be unique task IDs in the selected suite")
    passed = run_suite(tasks, args.runs, args.out, reuse_frame=args.reuse_frame)
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
