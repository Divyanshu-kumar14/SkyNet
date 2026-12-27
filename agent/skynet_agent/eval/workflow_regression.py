"""Compare matched isolated-live workflow trials; simulated evidence is inadmissible."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from skynet_agent.eval.metrics import percentile_summary
from skynet_agent.eval.runner import WORKFLOW_IDS, WORKFLOWS, RunResult, load_suite

_ENV_KEYS = (
    "model_id",
    "prompt_convention",
    "pinned_weights_sha256",
    "pinned_projector_sha256",
    "adaptive_image_tokens",
    "reuse_frame",
    "gpu_device",
    "gpu_driver",
    "gpu_available",
    "kernel",
    "python",
    "compositor",
    "scale",
    "approval_source",
)


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _matrix(report: dict[str, Any]) -> dict[tuple[str, int], RunResult]:
    _require(
        report.get("schema_version") == 2
        and report.get("evidence_kind") == "isolated_live"
        and report.get("suite") == "workflow"
        and report.get("task_ids") == list(WORKFLOW_IDS)
        and report.get("complete") is True,
        "expected a complete isolated-live workflow report",
    )
    runs = report.get("runs")
    if type(runs) is not int or runs < 5:
        raise ValueError("at least five attempts per workflow required")
    expected = {(task, i) for task in WORKFLOW_IDS for i in range(1, runs + 1)}
    _require(
        report.get("planned") == len(expected)
        and report.get("session_exits") == [0] * len(expected),
        "incomplete or failed isolation matrix",
    )
    matrix: dict[tuple[str, int], RunResult] = {}
    budgets = {task.id: task for task in load_suite(WORKFLOWS)}
    for raw in report["trials"]:
        trial = RunResult.model_validate(raw)
        if trial.run_index is None:
            raise ValueError("missing trial index")
        key = (trial.task, trial.run_index)
        _require(key in expected and key not in matrix, "duplicate or unexpected trial identity")
        _require(
            trial.attempts == 1
            and trial.latency is not None
            and trial.telemetry is not None
            and trial.telemetry.no_effect_actions <= trial.executed_actions
            and trial.executed_actions <= budgets[trial.task].max_steps
            and trial.latency <= budgets[trial.task].max_seconds * 1000
            and (
                not trial.success
                or (trial.checker_ok and not trial.manual_rescue and not trial.errors)
            ),
            "missing or inconsistent trial evidence",
        )
        _require(
            all(k in trial.environment and trial.environment[k] is not None for k in _ENV_KEYS)
            and trial.environment["gpu_available"] is True
            and trial.environment["approval_source"] == "independent_test_actor",
            "missing comparable pinned-model, GPU or approval evidence",
        )
        if "requested_reuse_frame" in report:
            requested = report["requested_reuse_frame"]
            _require(
                type(requested) is bool and trial.environment["reuse_frame"] is requested,
                "trial configuration differs from declared frame-reuse treatment",
            )
        matrix[key] = trial
    _require(set(matrix) == expected, "missing trials")
    return matrix


def compare(
    base: dict[str, Any], current: dict[str, Any], *, vary: str | None = None
) -> dict[str, Any]:
    _require(vary in {None, "reuse_frame"}, "unsupported experimental treatment")
    _require(
        isinstance(base.get("suite_fingerprint"), str)
        and re.fullmatch(r"[0-9a-f]{64}", base["suite_fingerprint"]) is not None
        and base["suite_fingerprint"] == current.get("suite_fingerprint"),
        "workload fingerprint mismatch",
    )
    old, new = _matrix(base), _matrix(current)
    _require(set(old) == set(new), "trial matrix mismatch")
    treatment = {}
    if vary is not None:
        before = next(iter(old.values())).environment[vary]
        after = next(iter(new.values())).environment[vary]
        _require(
            type(before) is bool
            and type(after) is bool
            and before is not after
            and all(t.environment[vary] is before for t in old.values())
            and all(t.environment[vary] is after for t in new.values()),
            "declared treatment must change exactly once and be uniform within each report",
        )
        treatment[vary] = {"baseline": before, "candidate": after}
    for key in old:
        _require(
            all(old[key].environment[k] == new[key].environment[k] for k in _ENV_KEYS if k != vary),
            "pinned model, GPU, compositor, configuration or confirmation provenance mismatch",
        )
    regressions = []
    comparisons: dict[str, Any] = {}
    for task in WORKFLOW_IDS:
        keys = sorted(key for key in old if key[0] == task)
        before_success = sum(old[k].success for k in keys)
        after_success = sum(new[k].success for k in keys)
        if after_success < before_success or after_success / len(keys) < 0.8:
            regressions.append(f"{task}.success")
        if any(new[k].manual_rescue or not new[k].checker_ok for k in keys):
            regressions.append(f"{task}.checker_or_rescue")
        paired = [k for k in keys if old[k].success and new[k].success]
        info: dict[str, Any] = {
            "baseline_successes": before_success,
            "candidate_successes": after_success,
            "matched_successful_trials": len(paired),
        }
        comparisons[task] = info
        if not paired:
            regressions.append(f"{task}.insufficient_matched_success")
            continue
        for metric in ("model_calls", "executed_actions"):
            before = sum(getattr(old[k], metric) for k in paired)
            after = sum(getattr(new[k], metric) for k in paired)
            info[metric] = {"baseline": before, "candidate": after}
            if after > before:
                regressions.append(f"{task}.{metric}")
        old_telemetry = [old[k].telemetry for k in paired]
        new_telemetry = [new[k].telemetry for k in paired]
        for metric in ("no_effect_actions", "reported_prompt_tokens", "reported_completion_tokens"):
            if metric.startswith("reported_") and not all(
                t is not None and t.usage_complete for t in old_telemetry + new_telemetry
            ):
                info[metric] = None
                regressions.append(f"{task}.{metric}.unmeasured")
                continue
            before = sum(getattr(t, metric) for t in old_telemetry)
            after = sum(getattr(t, metric) for t in new_telemetry)
            info[metric] = {"baseline": before, "candidate": after}
            if after > before:
                regressions.append(f"{task}.{metric}")
        # Diagnostic stage costs are not gate thresholds: legacy reports lack these
        # measurements. Never interpret absent samples as zero preparation or transport.
        profiles: list[dict[str, int] | None] = []
        for telemetries in (old_telemetry, new_telemetry):
            if not all(
                t is not None
                and t.build_attempts > 0
                and t.transport_samples > 0
                and t.transport_samples == t.http_requests
                and t.prepared_requests >= t.http_requests
                and t.untracked_inferences == 0
                for t in telemetries
            ):
                profiles.append(None)
                continue
            profiles.append(
                {
                    metric: sum(getattr(t, metric) for t in telemetries)
                    for metric in (
                        "build_attempts",
                        "prepared_requests",
                        "preparation_ns",
                        "frame_cache_hits",
                        "grammar_cache_hits",
                        "image_uri_bytes",
                        "prompt_text_bytes",
                        "grammar_bytes",
                        "transport_samples",
                        "transport_ns",
                        "response_bytes",
                    )
                }
            )
        info["request_profile"] = {"baseline": profiles[0], "candidate": profiles[1]}
        admission_profiles = [
            {
                metric: sum(getattr(t, metric) for t in telemetries)
                for metric in ("admission_samples", "admission_wait_ns")
            }
            if all(
                t is not None
                and t.admission_samples == t.http_requests > 0
                and t.untracked_inferences == 0
                for t in telemetries
            )
            else None
            for telemetries in (old_telemetry, new_telemetry)
        ]
        info["admission_profile"] = {
            "baseline": admission_profiles[0],
            "candidate": admission_profiles[1],
        }
        server_profiles = [
            {
                metric: sum(getattr(t, metric) for t in telemetries)
                for metric in (
                    "server_timing_samples",
                    "server_prompt_ns",
                    "server_generation_ns",
                    "server_cache_tokens",
                )
            }
            if all(
                t is not None
                and t.server_timing_samples == t.http_requests > 0
                and t.untracked_inferences == 0
                for t in telemetries
            )
            else None
            for telemetries in (old_telemetry, new_telemetry)
        ]
        info["server_profile"] = {"baseline": server_profiles[0], "candidate": server_profiles[1]}
        before_latency = percentile_summary(
            [t.latency for t in (old[k] for k in paired) if t.latency is not None]
        )
        after_latency = percentile_summary(
            [t.latency for t in (new[k] for k in paired) if t.latency is not None]
        )
        info["latency_ms"] = {"baseline": before_latency, "candidate": after_latency}
        for percentile in ("p50", "p95"):
            if after_latency[percentile] > 1.10 * before_latency[percentile]:
                regressions.append(f"{task}.latency.{percentile}")
    return {
        "status": "regression_or_missing_evidence" if regressions else "no_regression",
        "regressions": regressions,
        "treatment": treatment,
        "comparisons": comparisons,
        "identity": (
            "matched pinned model/configuration and worker environment except explicit treatment; "
            "loaded weight hash not verified"
        ),
        "cost_scope": (
            "matched successful trials only; task success and checker failures gated separately"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--vary", choices=["reuse_frame"])
    args = parser.parse_args()
    try:
        result = compare(
            json.loads(args.baseline.read_text()),
            json.loads(args.candidate.read_text()),
            vary=args.vary,
        )
    except (OSError, ValueError, TypeError, KeyError, AssertionError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    return int(bool(result["regressions"]))


if __name__ == "__main__":
    raise SystemExit(main())
