"""Offline comparison of measured Phase 2 task and click-loop artifacts."""

import argparse
import json
import math
from pathlib import Path
from typing import Any

from skynet_agent.eval.metrics import percentile_summary

TASKS = ("t06-compose", "t07-draft", "t08-send-confirm", "t09-scroll", "t10-drag")
STAGES = ("click_loop_ms", "frame_to_dispatch_ms", "model_latency_ms", "dispatch_to_result_ms")


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("incomplete or inconsistent benchmark evidence")


def count(value: Any) -> int:
    require(type(value) is int and value >= 0)
    return int(value)


def duration(value: Any) -> float:
    require(type(value) in (int, float) and math.isfinite(value) and value >= 0)
    return float(value)


def summarize(tasks: dict[str, Any], clicks: dict[str, Any]) -> dict[str, Any]:
    for report in (tasks, clicks):
        require(
            bool(report["measured"])
            and bool(report["model"]["id"])
            and bool(report["environment"]["gpu"])
        )
    require(
        tasks["model"] == clicks["model"]
        and tasks["environment"]["gpu"] == clicks["environment"]["gpu"]
    )
    require(set(tasks["tasks"]) == set(TASKS) and clicks["task"] == "t06-compose")
    wins = {}
    calls = {}
    times = []
    for task in TASKS:
        rows = tasks["tasks"][task]["records"]
        require(sorted(count(r["run"]) for r in rows) == [1, 2, 3, 4, 5])
        wins[task] = 0
        calls[task] = 0
        for row in rows:
            require(row["task"] == task and type(row["success"]) is bool)
            if row["success"]:
                require(
                    row["agent_ok"] is True
                    and row["checker_ok"] is True
                    and row["manual_rescue"] is False
                )
                wins[task] += 1
            calls[task] += count(row["model_calls"])
            times.append(duration(row["latency_ms"]))
    samples = clicks["samples"]
    failed = count(clicks["failed_attempts"])
    require(
        len(samples)
        == count(clicks["successful_clicks"])
        == count(clicks["actions_requested"])
        == 200
    )
    require(count(clicks["attempts"]) == len(samples) + failed)
    require(len({s["result_action_id"] for s in samples}) == len(samples))
    for sample in samples:
        require(sample["result_ok"] is True and bool(sample["result_action_id"]))
        require(
            abs(
                sample["click_loop_ms"]
                - sample["frame_to_dispatch_ms"]
                - sample["dispatch_to_result_ms"]
            )
            <= 0.01
        )
    stages = {key: percentile_summary([duration(s[key]) for s in samples]) for key in STAGES}
    peak = count(tasks["environment"]["peak_sampled_vram_mib"])
    require(peak > 0)
    return dict(
        wins=wins,
        successes=sum(wins.values()),
        model_calls=calls,
        total_model_calls=sum(calls.values()),
        task_ms=percentile_summary(times),
        stages=stages,
        failed_attempts=failed,
        peak_vram_mib=peak,
    )


def compare(base: dict[str, Any], current: dict[str, Any]) -> list[str]:
    issues = []
    for task in TASKS:
        if current["wins"][task] < base["wins"][task]:
            issues.append(task)
    for key in ("failed_attempts", "total_model_calls", "peak_vram_mib"):
        if current[key] > base[key]:
            issues.append(key)
    for name in (*STAGES, "task_ms"):
        before, after = (
            r[name] if name == "task_ms" else r["stages"][name] for r in (base, current)
        )
        for p in ("p50", "p95"):
            if after[p] > before[p] * 1.10:
                issues.append(f"{name}.{p}")
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", type=Path)
    parser.add_argument("clicks", type=Path)
    parser.add_argument("--baseline", type=Path, nargs=2, metavar=("TASKS", "CLICKS"))
    args = parser.parse_args(argv)
    try:
        tasks, clicks = (json.loads(p.read_text()) for p in (args.tasks, args.clicks))
        current = summarize(tasks, clicks)
        report: dict[str, Any] = {"status": "summary", "current": current}
        if args.baseline:
            old_tasks, old_clicks = (json.loads(p.read_text()) for p in args.baseline)
            base = summarize(old_tasks, old_clicks)
            for a, b in ((tasks, old_tasks), (clicks, old_clicks)):
                require(
                    a["model"] == b["model"] and a["environment"]["gpu"] == b["environment"]["gpu"]
                )
                require(a["confirmation_provenance"] == b["confirmation_provenance"])
            issues = compare(base, current)
            report.update(
                status="regression" if issues else "no_regression",
                baseline=base,
                regressions=issues,
            )
    except OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError:
        parser.error("invalid evidence or mismatched model, GPU or confirmation provenance")
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(report["status"] == "regression")


if __name__ == "__main__":
    raise SystemExit(main())
