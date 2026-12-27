"""Compare matched model-only inference reports without promoting a profile."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from skynet_agent.eval.inference import PROFILES, percentiles, treatment
from skynet_agent.models.base import ModelManifest


def compare(base: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    name = candidate["profile"]
    if base["profile"] != "baseline" or name not in PROFILES:
        raise ValueError("expected baseline and a known treatment")
    for report in (base, candidate):
        if (
            report["status"] != "measured"
            or report["budget_exceeded"]
            or report["resource_sampling_errors"]
            or report["vram_high_water_mib_sampled"] is None
            or "--log-verbosity" in report["command"]
            or report.get("stream_diagnostic", False)
        ):
            raise ValueError("incomplete, over-budget or diagnostic report")
    for key in (
        "version",
        "workload_sha256",
        "runtime",
        "runs",
        "vram_budget_bytes",
        "request_timeout_s",
    ):
        if base[key] != candidate[key]:
            raise ValueError(f"mismatched {key}")
    for key in ("cpu", "kernel", "python"):
        if base["hardware"][key] != candidate["hardware"][key]:
            raise ValueError(f"mismatched hardware {key}")
    for key in ("uuid", "name", "driver", "total_mib"):
        if base["hardware"]["gpu"][key] != candidate["hardware"]["gpu"][key]:
            raise ValueError(f"mismatched GPU {key}")
    for key in ("MemTotal", "SwapTotal"):
        if base["hardware"]["memory"][key] != candidate["hardware"]["memory"][key]:
            raise ValueError(f"mismatched memory {key}")
    expected = treatment(ModelManifest(**base["model"]), name)
    if candidate["model"] != asdict(expected):
        raise ValueError("model pins or treatment differ")
    command = base["command"].copy()
    for flag, value in (
        ("-ngl", expected.ngl),
        ("-c", expected.context),
        ("--image-max-tokens", expected.image_max_tokens),
    ):
        command[command.index(flag) + 1] = str(value)
    if candidate["command"] != command + list(PROFILES[name]):
        raise ValueError("command differs beyond the treatment")

    def matrix(report: dict[str, Any]) -> dict[tuple[int, str, int], dict[str, Any]]:
        rows = {(r["run"], r["case"], r["repeat"]): r for r in report["samples"]}
        if len(rows) != len(report["samples"]) or len(rows) != report["summary"]["planned"]:
            raise ValueError("incomplete or duplicate sample matrix")
        return rows

    before, after = matrix(base), matrix(candidate)
    if not before or before.keys() != after.keys():
        raise ValueError("unmatched request pairs")
    p95_before = percentiles([r["wall_ms"] for r in before.values()])["p95"]
    p95_after = percentiles([r["wall_ms"] for r in after.values()])["p95"]
    if p95_before is None or p95_after is None or p95_before <= 0:
        raise ValueError("invalid baseline latency")
    initial_delta = candidate["hardware"]["gpu"]["used_mib"] - base["hardware"]["gpu"]["used_mib"]
    peak_delta = candidate["vram_high_water_mib_sampled"] - base["vram_high_water_mib_sampled"]
    return {
        "profile": name,
        "paired_requests": len(before),
        "grounding_hit_delta": sum(r["hit"] for r in after.values())
        - sum(r["hit"] for r in before.values()),
        "lost_grounding_hits": sum(before[k]["hit"] and not after[k]["hit"] for k in before),
        "new_validation_failures": sum(
            before[k]["valid"] and not after[k]["valid"] for k in before
        ),
        "p95_wall_ms_delta_percent": round(100 * (p95_after / p95_before - 1), 3),
        "vram_delta_mib": peak_delta,
        "initial_vram_delta_mib": initial_delta,
        "peak_minus_initial_delta_mib": peak_delta - initial_delta,
        "paired_wall_ms_delta": percentiles(
            [after[k]["wall_ms"] - before[k]["wall_ms"] for k in before]
        ),
        "promotion": "not_evaluated_requires_matched_full_task_gate",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidates", type=Path, nargs="+")
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_text())
    print(
        json.dumps(
            [compare(baseline, json.loads(p.read_text())) for p in args.candidates], indent=2
        )
    )


if __name__ == "__main__":
    main()
