"""Report independent release suites from matched disposable-session evidence."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from skynet_agent.eval.metrics import percentile, percentile_summary
from skynet_agent.eval.runner import (
    TASKS,
    WORKFLOWS,
    RunResult,
    evidence_summary,
    load_suite,
    suite_fingerprint,
)
from skynet_agent.eval.stats import paired_bootstrap_ci, wilson_interval

VM_TASKS = {"t03-wifi-fixture", "t04-volume-fixture"}
ENV_KEYS = (
    "kernel",
    "python",
    "compositor",
    "scale",
    "outputs",
    "model_id",
    "prompt_convention",
    "adaptive_image_tokens",
    "reuse_frame",
    "approval_source",
)


def _failure(trial: RunResult, session_exit: int) -> str:
    if trial.success:
        return "pass"
    errors = set(trial.errors)
    if session_exit:
        return "session_timeout" if session_exit == 124 else "isolation_or_cleanup_failed"
    if not trial.attempts:
        return "unavailable:" + (trial.errors[0] if errors else "unknown")
    if trial.manual_rescue:
        return "manual_rescue"
    if "timeout" in errors:
        return "task_timeout"
    if trial.agent_error:
        return "agent:" + trial.agent_error
    if "approval_missing_or_pending" in errors:
        return "confirmation"
    if "end_state_mismatch" in errors:
        return "end_state_mismatch"
    return "invalid_evidence" if errors - {"agent_failed"} else "agent_failed"


def _percentile_ci(timings: list[float]) -> dict[str, Any] | None:
    if not timings:
        return None
    summary: dict[str, Any] = percentile_summary(timings)
    if len(timings) >= 5:
        rng = random.Random(20)
        samples = [percentile_summary(rng.choices(timings, k=len(timings))) for _ in range(2000)]
        summary["bootstrap95"] = {
            key: [percentile([sample[key] for sample in samples], q) for q in (2.5, 97.5)]
            for key in ("p50", "p95", "p99")
        }
    return summary


def summarize(paths: list[Path], suite: str) -> dict[str, Any]:
    tasks = load_suite(WORKFLOWS if suite == "workflow" else TASKS)
    ids = {task.id for task in tasks}
    budgets = {task.id: task.max_steps for task in tasks}
    matrix: dict[tuple[str, int], dict[str, Any]] = {}
    lanes = []
    rounds = None
    workload = None
    primary_commit = None
    for path in paths:
        data = json.loads(path.read_text())
        runs = data["runs"]
        if (
            data.get("schema_version") != 2
            or data.get("evidence_kind") != "isolated_live"
            or data.get("mode") != "local"
            or type(runs) is not int
            or runs < 1
            or (rounds is not None and rounds != runs)
        ):
            raise ValueError(f"incompatible evidence in {path}")
        rounds = runs
        declared = set(data["task_ids"])
        if not declared or declared - ids or len(declared) != len(data["task_ids"]):
            raise ValueError(f"unexpected task IDs in {path}")
        if data["planned"] != len(declared) * runs:
            raise ValueError(f"incorrect planned count in {path}")
        host = data["host"]
        vm = suite == "legacy" and declared == VM_TASKS
        if vm:
            if workload is None:
                raise ValueError("provide the full-suite report before the VM report")
            if data["suite_fingerprint"] != suite_fingerprint(
                [task for task in tasks if task.id in VM_TASKS]
            ):
                raise ValueError("VM fixture workload does not match the checked-in fixture")
            if host.get("virtualization") not in {"kvm", "qemu"}:
                raise ValueError("T03/T04 replacement requires KVM/QEMU evidence")
        else:
            if workload is not None or declared != ids or data["suite"] != suite:
                raise ValueError("expected one primary full-suite report")
            workload = data["suite_fingerprint"]
            primary_commit = host.get("commit")
        lane = {
            "file": path.name,
            "workload": data["suite_fingerprint"],
            "host": host,
            "vram": data["vram"],
            "vm": vm,
        }
        lanes.append(lane)
        seen = set()
        for raw, code in zip(data["trials"], data["session_exits"], strict=True):
            trial = RunResult.model_validate(raw)
            if trial.run_index is None:
                raise ValueError("missing round identity")
            key = (trial.task, trial.run_index)
            if (
                trial.task not in declared
                or trial.run_index not in range(1, runs + 1)
                or key in seen
                or trial.executed_actions > budgets[trial.task]
                or (
                    vm
                    and trial.attempts
                    and trial.environment.get("fixture")
                    not in {"networkmanager-isolated", "pipewire-isolated"}
                )
                or (
                    trial.success
                    and (
                        code != 0
                        or trial.attempts != 1
                        or not trial.checker_ok
                        or trial.manual_rescue
                        or trial.errors
                    )
                )
            ):
                raise ValueError(f"invalid session evidence {key} in {path}")
            seen.add(key)
            previous = matrix.get(key)
            if previous and (
                not vm or previous["classification"] != "unavailable:requires_snapshot_vm"
            ):
                raise ValueError(f"duplicate or attempted slot {key}")
            matrix[key] = {
                "task": trial.task,
                "round": trial.run_index,
                "source": path.name,
                "classification": _failure(trial, code),
                "exit": code,
                "trial": trial,
                "vm": vm,
            }
    if workload is None or rounds is None:
        raise ValueError("an isolated primary full-suite report is required")
    if not primary_commit or any(lane["host"].get("commit") != primary_commit for lane in lanes):
        raise ValueError("evidence has different or missing source revisions")

    planned = rounds * len(tasks)
    groups: dict[str, list[RunResult]] = defaultdict(list)
    for row in matrix.values():
        if row["trial"].attempts and row["exit"] == 0:
            groups[row["task"]].append(row["trial"])
    observed = [trial for group in groups.values() for trial in group]
    complete = len(observed) == planned
    task_metrics: dict[str, dict[str, Any]] = {}
    for task in tasks:
        group = groups[task.id]
        passes = sum(t.success for t in group)
        task_metrics[task.id] = {
            "successes": passes,
            "attempts": len(group),
            "planned": rounds,
            "wilson95": wilson_interval(passes, len(group)) if group else None,
            "flaky": 0 < passes < len(group),
        }
    passes = sum(t.success for t in observed)
    flaky = sum(row["flaky"] for row in task_metrics.values())
    checks = sum(t.checker_ok for t in observed)
    rescues = sum(t.manual_rescue for t in observed)
    primary = next(lane for lane in lanes if not lane["vm"])
    model_verified = primary["host"]["model"]["verified"]
    reasons = []
    if rounds < 5 or not complete:
        reasons.append("incomplete_five_round_matrix")
    if not model_verified:
        reasons.append("unverified_model")
    if checks < len(observed):
        reasons.append("independent_end_state_failures")
    if rescues:
        reasons.append("manual_rescue")
    if suite == "legacy":
        if passes / planned < 0.70:
            reasons.append("legacy_success_below_70_percent")
        if flaky / len(tasks) >= 0.05:
            reasons.append("legacy_flake_at_or_above_5_percent")
    else:
        if any(item["successes"] / rounds < 0.80 for item in task_metrics.values()):
            reasons.append("workflow_task_success_below_80_percent")
        if any(
            t.latency is None
            or t.telemetry is None
            or t.environment.get("approval_source") != "independent_test_actor"
            for t in observed
        ):
            reasons.append("missing_workflow_telemetry_or_confirmation_provenance")
    classification = Counter(row["classification"] for row in matrix.values())
    if missing := planned - len(matrix):
        classification["not_run"] = missing
    metrics = evidence_summary(observed, planned)
    return {
        "suite": suite,
        "status": "PASS"
        if not reasons
        else "BLOCKED"
        if not complete or not model_verified
        else "FAIL",
        "reasons": reasons,
        "rounds": rounds,
        "planned": planned,
        "attempts": len(observed),
        "successes": passes,
        "wilson95": wilson_interval(passes, len(observed)) if observed else None,
        "flaky": flaky,
        "manual_rescues": rescues,
        "approvals": sum(t.approvals for t in observed),
        "checker_passes": checks,
        "tasks": task_metrics,
        "outcomes": dict(classification),
        "latency_ms": _percentile_ci([t.latency for t in observed if t.latency is not None]),
        "metrics": metrics,
        "lanes": lanes,
        "trials": [
            {**row, "trial": row["trial"].model_dump()} for _, row in sorted(matrix.items())
        ],
    }


def compare(base: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare paired rounds after checking workload, hardware and trial configuration."""

    def comparable_lanes(report: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "workload": lane["workload"],
                "profile": lane["host"]["build_profile"],
                "hardware": {
                    k: v
                    for k, v in (lane["vram"]["device"] or {}).items()
                    if k in {"uuid", "name", "driver", "total_mib"}
                },
                "kernel": lane["host"]["kernel"],
                "cpu": [
                    row
                    for row in json.loads(lane["host"]["cpu"] or "{}").get("lscpu", [])
                    if row["field"] in {"Architecture:", "Model name:", "CPU(s):"}
                ],
                "model": lane["host"]["model"],
                "virtualization": lane["host"]["virtualization"],
            }
            for lane in sorted(report["lanes"], key=lambda entry: entry["vm"])
        ]

    if (
        base["suite"] != current["suite"]
        or base["rounds"] != current["rounds"]
        or base["rounds"] < 5
        or any(r["attempts"] != r["planned"] for r in (base, current))
        or any("unverified_model" in r["reasons"] for r in (base, current))
        or comparable_lanes(base) != comparable_lanes(current)
    ):
        raise ValueError(
            "regression requires complete matched workload, model and hardware evidence"
        )
    per_round: dict[int, list[int]] = defaultdict(list)
    task_changes: Counter[str] = Counter()
    for left, right in zip(base["trials"], current["trials"], strict=True):
        if (left["task"], left["round"], left["vm"]) != (
            right["task"],
            right["round"],
            right["vm"],
        ):
            raise ValueError("regression trial slots differ")
        previous, candidate = left["trial"], right["trial"]
        if any(
            previous["environment"].get(key) != candidate["environment"].get(key)
            for key in ENV_KEYS
        ):
            raise ValueError("matched trial environment differs")
        change = int(candidate["success"]) - int(previous["success"])
        per_round[right["round"]].append(change)
        task_changes[right["task"]] += change
    ci = paired_bootstrap_ci([sum(changes) / len(changes) for changes in per_round.values()])
    return {
        "success_delta": ci.mean,
        "paired_round_bootstrap95": [ci.two_sided_lower, ci.two_sided_upper],
        "task_pass_deltas": dict(task_changes),
        "baseline_latency_ms": base["latency_ms"],
        "candidate_latency_ms": current["latency_ms"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["legacy", "workflow"], required=True)
    parser.add_argument("--baseline", type=Path, nargs="+")
    parser.add_argument("--out", type=Path)
    parser.add_argument("reports", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        current = summarize(args.reports, args.suite)
        if args.baseline:
            current["comparison"] = compare(summarize(args.baseline, args.suite), current)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, f"suite-report: {exc}\n")
    output = json.dumps(current, sort_keys=True, indent=2) + "\n"
    if args.out:
        args.out.write_text(output)
    else:
        print(output, end="")
    return 0 if current["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
