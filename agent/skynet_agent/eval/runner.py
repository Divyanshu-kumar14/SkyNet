"""One disposable namespace per attempt. Only the parent writes evaluation results."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from skynet_agent.eval.stats import wilson_interval
from skynet_agent.verify import expects_from_payload

ROOT = Path(__file__).resolve().parents[3]
TASKS = ROOT / "tasks"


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
    attempts: int = 0
    latency: float | None = None  # milliseconds, agent request through response
    errors: list[str] = []
    environment: dict[str, Any] = {}
    checker_ok: bool = False
    route: str | None = None
    model_calls: int = 0
    executed_actions: int = 0
    retries: int = 0


def load_task(directory: Path) -> Task:
    if directory.is_symlink() or directory.resolve().parent != TASKS:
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


def load_suite(directory: Path) -> list[Task]:
    if directory.resolve() != TASKS:
        return [load_task(directory)]
    tasks = [load_task(path) for path in sorted(TASKS.glob("t[0-9][0-9]-*"))]
    if [task.id[:3] for task in tasks] != [f"t{i:02}" for i in range(1, 21)]:
        raise ValueError("suite must contain T01 through T20 exactly once")
    return tasks


def score(task: Task, response: dict[str, Any], *, checker_ok: bool, latency: float) -> RunResult:
    result = response.get("result") or {}
    details = result.get("details") or {}
    rescue = any(obj.get("manual_rescue", False) is not False for obj in (result, details))
    approvals = details.get("approvals", 0)
    errors = []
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
    if latency > task.max_seconds * 1000:
        errors.append("timeout")
    return RunResult(
        task=task.id,
        success=not errors,
        checker_ok=checker_ok,
        manual_rescue=rescue,
        approvals=approvals,
        errors=errors,
        attempts=1,
        latency=latency,
        route=result.get("route_kind"),
        model_calls=result.get("model_calls", 0),
        executed_actions=result.get("executed_actions", 0),
        retries=details.get("retries", 0),
    )


def read_trial(task: Task, completed: subprocess.CompletedProcess[str]) -> RunResult:
    if completed.returncode == 0:
        try:
            result = RunResult.model_validate_json(completed.stdout)
            if result.task == task.id:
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
        [sys.executable, str(TASKS / task.id / "check.py"), "--state-dir", str(state)],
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


def run_suite(tasks: list[Task], runs: int, out: Path) -> bool:
    out.mkdir(parents=True, exist_ok=True)
    trials: list[RunResult] = []
    session_exits: list[int] = []
    for index in range(runs):
        for task in tasks:
            proc = subprocess.run(
                [
                    str(ROOT / "scripts/test-session"),
                    "--timeout",
                    str(task.max_seconds + 40),
                    "--",
                    str(ROOT / "scripts/eval"),
                    "--worker",
                    task.id,
                ],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                text=True,
            )
            trial = read_trial(task, proc)
            session_exits.append(proc.returncode)
            print(index + 1, task.id, "passed" if trial.success else trial.errors, flush=True)
            trials.append(trial)
            if "isolation_or_cleanup_failed" in trial.errors:
                break
        if "isolation_or_cleanup_failed" in trials[-1].errors:
            break
    successes = sum(t.success for t in trials)
    total = len(tasks) * runs
    flaky = [task.id for task in tasks if len({t.success for t in trials if t.task == task.id}) > 1]
    complete = len(trials) == total and all(t.attempts for t in trials)
    passed = (
        complete
        and successes / total >= 0.70
        and len(flaky) / len(tasks) < 0.05
        and all(t.checker_ok and not t.manual_rescue for t in trials)
    )
    report = {
        "mode": "local",
        "runs": runs,
        "planned": total,
        "complete": complete,
        "successes": successes,
        "success_rate": successes / total,
        "wilson95": wilson_interval(successes, total) if complete else None,
        "flaky_tasks": flaky,
        "latency_unit": "ms",
        "approvals": sum(t.approvals for t in trials),
        "manual_rescues": sum(t.manual_rescue for t in trials),
        "session_exits": session_exits,
        "release_gate": passed and runs >= 5 and len(tasks) == 20,
        "trials": [t.model_dump() for t in trials],
    }
    (out / "suite.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", type=Path, default=TASKS)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--mode", choices=["local"], default="local")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--check-fixtures", action="store_true")
    args = parser.parse_args()
    if args.worker or args.check_fixtures:
        _preflight()
        if args.check_fixtures:
            check_fixtures()
        else:
            from tasks.setup.runtime import run_task

            task = load_task(TASKS / args.worker)
            result = run_task(task, _check)
            _preflight()
            print(result.model_dump_json())
        return 0
    if not args.out or args.runs < 1:
        parser.error("--out and a positive --runs are required")
    return 0 if run_suite(load_suite(args.suite), args.runs, args.out) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
