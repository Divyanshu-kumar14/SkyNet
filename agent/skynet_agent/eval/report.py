"""Generate deterministic RESULTS.md from committed result JSON artifacts.

Usage:
    uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md

Every number in the generated report is either copied from a committed JSON
field or computed from committed samples with :mod:`skynet_agent.eval.metrics`
or :mod:`skynet_agent.eval.stats`. Missing or unmeasured values are rendered
as "not measured" / "unavailable"—never fabricated. The generator emits no
timestamps or host state, so identical inputs produce byte-identical output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from skynet_agent.eval import metrics, stats

GENERATE_COMMAND = (
    "uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md"
)
EXPECTED_INPUTS: tuple[str, ...] = (
    "phase0/bench-physical.json",
    "phase1/agent-service.json",
    "phase1/agent-unit-network.json",
    "phase1/lifecycle.json",
    "phase2-task11.json",
    "phase2-task11-runs.json",
    "phase2-qwen3-vl-runs.json",
    "click-loop-jedi-200.json",
    "model-smoke.json",
    "grounding-jedi-firefox100.json",
    "vram-soak-30min.json",
)


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return payload


def _key(mapping: Any, *keys: str, default: Any = None) -> Any:
    current = mapping
    for key in keys:
        if not isinstance(current, Mapping) or key not in current:
            return default
        current = current[key]
    return current


def _mapping(value: Any) -> dict[str, Any]:
    """Return a plain dict view of a JSON object field, or an empty dict."""

    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _text(value: Any, *, default: str = "not measured", limit: int | None = None) -> str:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        rendered = json.dumps(value, sort_keys=True, ensure_ascii=False)
    else:
        rendered = str(value)
    rendered = rendered.replace("\r", " ").replace("\n", " ").strip()
    if not rendered:
        return default
    if limit is not None and len(rendered) > limit:
        rendered = rendered[: max(0, limit - 3)].rstrip() + "..."
    return rendered.replace("|", "\\|")


def _num(value: Any, digits: int = 3) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not measured"
    number = float(value)
    if not math.isfinite(number):
        return "not measured"
    return f"{number:.{digits}f}"


def _int(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int):
        return "not measured"
    return str(value)


def _bool(value: Any) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "not measured"


def _pct(value: Any, digits: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not measured"
    if not math.isfinite(float(value)):
        return "not measured"
    return f"{float(value) * 100.0:.{digits}f}%"


def _signed_pct(value: Any, digits: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not measured"
    if not math.isfinite(float(value)):
        return "not measured"
    return f"{float(value) * 100.0:+.{digits}f}%"


def _signed_pp(value: Any, digits: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not measured"
    if not math.isfinite(float(value)):
        return "not measured"
    return f"{float(value) * 100.0:+.{digits}f} pp"


def _wilson_cell(successes: int, n: int) -> str:
    low, high = stats.wilson_interval(successes, n)
    return f"[{low:.6f}, {high:.6f}]"


def _wilson_from_pair(low: Any, high: Any) -> str:
    if (
        isinstance(low, (int, float))
        and not isinstance(low, bool)
        and isinstance(high, (int, float))
        and not isinstance(high, bool)
    ):
        return f"[{float(low):.6f}, {float(high):.6f}]"
    return "not measured"


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(_text(header, default="") for header in headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_text(cell) for cell in row) + " |")
    return lines


def _metadata_table(pairs: Iterable[Sequence[Any]]) -> list[str]:
    return _table(("Field", "Value"), [[name, value] for name, value in pairs])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _data_files(results_dir: Path) -> list[Path]:
    if not results_dir.exists():
        return []
    files: list[Path] = []
    for path in sorted(results_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".json" or path.name == "dependency-scan.md":
            files.append(path)
    return files


def _numeric_values(records: Any, key: str) -> list[float]:
    if not isinstance(records, list):
        return []
    values: list[float] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        value = record.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number):
                values.append(number)
    return values


def _record_success(record: Mapping[str, Any]) -> bool:
    return (
        record.get("success", True) is True
        and record.get("checker_ok") is True
        and record.get("agent_ok") is True
        and record.get("manual_rescue") is False
    )


def _sum_field(records: Sequence[Mapping[str, Any]], key: str) -> int | None:
    if not records or not any(key in record for record in records):
        return None
    total = 0
    for record in records:
        value = record.get(key)
        if isinstance(value, bool):
            total += int(value)
        elif isinstance(value, int):
            total += value
    return total


def _render_header() -> list[str]:
    return [
        "# SkyNet measured results",
        "",
        "> Generated from committed result artifacts. Do not edit by hand.",
        f"> Regenerate with: `{GENERATE_COMMAND}`",
        ">",
        "> Identical committed inputs produce byte-identical output; no generation",
        "> timestamp or host state is embedded. Missing or unmeasured values are marked",
        '> "not measured" or "unavailable", never fabricated.',
        "",
        "This report covers only the committed JSON under `results/`. It makes no",
        '"better than Skydive overall" claim: no direct Skydive benchmark is present',
        "in these artifacts. Model-only latency, full click-loop latency, and",
        "synthetic-screen grounding are reported as separate scopes.",
        "",
    ]


def _render_inputs(results_dir: Path) -> list[str]:
    lines = ["## Input manifest", ""]
    files = _data_files(results_dir)
    rows = []
    for path in files:
        relative = path.relative_to(results_dir).as_posix()
        rows.append([f"`results/{relative}`", path.stat().st_size, _sha256(path)])
    if rows:
        lines += _table(("Committed artifact", "Bytes", "SHA-256"), rows)
    else:
        lines += ["No committed result artifacts found — all metrics below are not measured."]
    missing = [relative for relative in EXPECTED_INPUTS if not (results_dir / relative).is_file()]
    if missing:
        lines += [
            "",
            "Missing expected committed inputs (treated as not measured): "
            + ", ".join(f"`results/{relative}`" for relative in missing),
        ]
    else:
        lines += ["", "All expected core inputs are present."]
    lines.append("")
    return lines


def _trial_total(trials: list[dict[str, Any]], key: str) -> int | str:
    if not trials or any(type(t.get(key)) is not int or t[key] < 0 for t in trials):
        return "unavailable"
    return sum(int(t[key]) for t in trials)


def _render_local_suites(results_dir: Path) -> list[str]:
    lines = ["## Local fixture evaluation", ""]
    for path in sorted(results_dir.glob("*/suite.json")):
        data = json.loads(path.read_text())
        trials, exits = data["trials"], data["session_exits"]
        runs, planned = data["runs"], data["planned"]
        if not 0 < len(trials) <= planned or len(exits) != len(trials):
            raise ValueError("missing or inconsistent session records")
        groups: dict[str, list[dict[str, Any]]] = {}
        for trial, code in zip(trials, exits, strict=True):
            groups.setdefault(trial["task"], []).append(trial)
            if trial["success"] and (
                code
                or not trial["attempts"]
                or not trial["checker_ok"]
                or trial["manual_rescue"]
                or trial["errors"]
            ):
                raise ValueError("invalid success in suite records")
        attempted = [t for t in trials if t["attempts"]]
        n = len(attempted)
        passed = sum(t["success"] for t in attempted)
        if passed != data["successes"]:
            raise ValueError("suite successes disagree with trial records")
        complete = (
            n == planned == 20 * runs
            and len(groups) == 20
            and not any(exits)
            and all(len(group) == runs for group in groups.values())
        )
        mixed = sum(len({t["success"] for t in g}) > 1 for g in groups.values())
        checks = sum(t["checker_ok"] for t in attempted)
        rescued = sum(t["manual_rescue"] for t in trials)
        green = (
            complete
            and runs >= 5
            and passed / planned >= 0.70
            and mixed / 20 < 0.05
            and checks == planned
            and not rescued
            and data["release_gate"] is True
        )
        status = "PASS" if green else "FAIL" if complete else "BLOCKED"
        date = path.parent.name
        lines += [
            f"### {date} · {status}",
            "",
            f"`./scripts/eval --suite tasks/ --runs {runs} --mode local --out results/{date}/`",
            "",
            f"Recorded {len(trials)}/{planned} scheduled slots across {runs} planned rounds. "
            f"The agent attempted {n}. {len(trials) - n} were unavailable or aborted.",
            "",
            f"- Successful scheduled slots {passed}/{planned} ({passed / planned:.1%}).",
            f"- Attempted slots only {passed}/{n}. Wilson 95% CI "
            f"{_wilson_cell(passed, n) if n else 'not measured'}.",
            f"- Approvals {sum(t['approvals'] for t in trials)}. Manual rescues {rescued}. "
            f"End-state checks passed {checks}/{n}.",
            f"- {exits.count(0)}/{len(exits)} wrappers exited zero after external sentinel checks.",
            f"- Mixed outcomes in {mixed} tasks. "
            + (
                f"Flake rate {mixed / 20:.1%}."
                if complete
                else "Incomplete coverage prevents a full-suite success CI or flake estimate."
            ),
            "",
        ]
        if attempted:
            lines += [
                f"Attempted trials recorded {_trial_total(attempted, 'model_calls')} model calls, "
                f"{_trial_total(attempted, 'executed_actions')} executed actions and "
                f"{_trial_total(attempted, 'retries')} retries.",
                "",
            ]
        rows = []
        for name, group in sorted(groups.items()):
            reasons = Counter(reason for t in group for reason in t["errors"])
            rows.append(
                [
                    name,
                    sum(t["attempts"] > 0 for t in group),
                    sum(t["success"] for t in group),
                    sum(t["approvals"] for t in group),
                    _trial_total([t for t in group if t["attempts"]], "model_calls"),
                    _trial_total([t for t in group if t["attempts"]], "retries"),
                    ", ".join(f"{k} × {v}" for k, v in sorted(reasons.items())) or "—",
                ]
            )
        lines += _table(
            ("Task", "Attempted", "Passed", "Approvals", "Calls", "Retries", "Failures / blockers"),
            rows,
        )
        lines += [
            "",
            "Each worker uses a fresh test-session. Pinned digests describe configuration. "
            "Loaded model identity requires separate attestation.",
            "",
        ]
        fields = sorted({key for t in trials for key in t["environment"]})
        lines += _table(
            ("Environment", "Observed values"),
            [
                [
                    key,
                    ", ".join(
                        sorted(
                            {
                                _text(t["environment"][key])
                                for t in trials
                                if key in t["environment"]
                            }
                        )
                    ),
                ]
                for key in fields
            ],
        )
        lines += ["", "Historical benchmarks below use separate inputs.", ""]
    return lines if len(lines) > 2 else lines + ["No dated suite results available.", ""]


def _render_phase2_overview(phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Phase 2 Task 11 status and gates", ""]
    if phase2 is None:
        lines += [
            "Not measured/unavailable: `results/phase2-task11.json` is missing.",
            "",
        ]
        return lines
    lines += [
        f"- Task: `{_text(phase2.get('task'))}`; measured: `{_text(phase2.get('measured'))}`; "
        f"recorded status: **{_text(phase2.get('status'))}**",
        "",
        "Recorded reason:",
        "",
        f"> {_text(phase2.get('reason'), default='not recorded')}",
        "",
    ]

    gates = _mapping(phase2.get("gates"))
    click = _mapping(gates.get("click_loop"))
    grounding = _mapping(gates.get("grounding"))
    tasks_gate = _mapping(gates.get("t06_t10_3_of_5_without_human_recovery"))
    vram = _mapping(gates.get("vram_high_water_30_min"))
    model_decision = _mapping(gates.get("model_decision"))
    qwen = _mapping(gates.get("qwen3_vl_4b_fallback_comparison"))
    ablation = _mapping(gates.get("image_token_ablation"))
    fallback = _mapping(gates.get("fallback_model_readiness"))
    smoke = _mapping(gates.get("task10_model_smoke"))

    rows = [
        [
            "Click loop",
            f"{_text(click.get('status'))}; target_met={_bool(click.get('target_met'))}",
            f"n={_int(click.get('n'))}, p50={_num(click.get('p50_ms'))} ms, "
            f"p95={_num(click.get('p95_ms'))} ms, p99={_num(click.get('p99_ms'))} ms; "
            f"attempts={_int(click.get('attempts'))}, failed={_int(click.get('failed_attempts'))}; "
            f"model-only p50={_num(click.get('model_only_p50_ms'))} ms, "
            f"p95={_num(click.get('model_only_p95_ms'))} ms; "
            f"evidence `{_text(click.get('evidence'), default='not recorded')}`",
        ],
        [
            "Grounding",
            f"{_text(grounding.get('status'))}; "
            f"thresholds_met={_bool(grounding.get('thresholds_met'))}",
            f"screens={_int(grounding.get('screens_labeled'))}, "
            f"scored={_int(grounding.get('predictions_scored'))}, "
            f"full_screen={_num(grounding.get('full_screen_accuracy'), 4)}, "
            f"crop_only={_num(grounding.get('crop_only_accuracy'), 4)}, "
            f"invalid={_int(grounding.get('invalid_predictions'))}, "
            f"p50={_num(grounding.get('model_decision_p50_ms'))} ms, "
            f"p95={_num(grounding.get('model_decision_p95_ms'))} ms; "
            f"report `{_text(grounding.get('report'), default='not recorded')}`",
        ],
        [
            "Model decision (grounding)",
            f"{_text(model_decision.get('status'))}; "
            f"target_met={_bool(model_decision.get('target_met'))}",
            f"n={_int(model_decision.get('n'))}, "
            f"p50={_num(model_decision.get('p50_ms'))} ms "
            f"(target < {_num(model_decision.get('p50_target_ms'))} ms), "
            f"p95={_num(model_decision.get('p95_ms'))} ms, "
            f"invalid={_int(model_decision.get('invalid_predictions'))}; "
            f"warm={_num(model_decision.get('warm_latency_ms'))} ms, "
            f"cold={_num(model_decision.get('cold_latency_ms'))} ms",
        ],
        [
            "T06-T10 5-run gate",
            f"{_text(tasks_gate.get('status'))}; passed={_bool(tasks_gate.get('passed'))}",
            f"runs_executed={_int(tasks_gate.get('runs_executed'))}, "
            f"latency p50={_num(_key(tasks_gate, 'latency_ms', 'p50'))} ms, "
            f"p95={_num(_key(tasks_gate, 'latency_ms', 'p95'))} ms; "
            f"evidence `{_text(tasks_gate.get('evidence'), default='not recorded')}`",
        ],
        [
            "30-minute VRAM high-water",
            f"{_text(vram.get('status'))}; below_target={_bool(vram.get('below_target'))}",
            f"high_water={_num(vram.get('high_water_gb'))} GiB "
            f"({_int(vram.get('peak_sampled_mib'))} MiB), target={_num(vram.get('target_gb'))} GB, "
            f"samples={_int(vram.get('samples'))}, duration={_num(vram.get('duration_s'), 1)} s",
        ],
        [
            "Fallback comparison (recorded)",
            f"{_text(qwen.get('decision'))}; {_text(qwen.get('status'))}",
            f"non_inferior_latency={_bool(qwen.get('non_inferior_latency'))}, "
            f"non_inferior_success={_bool(qwen.get('non_inferior_success'))}; "
            f"scope: {_text(qwen.get('measurement_scope'), limit=180)}",
        ],
        [
            "Image-token ablation",
            f"selected cap={_int(ablation.get('selected_image_max_tokens'))}",
            f"{_text(ablation.get('selection_reason'), limit=220)}",
        ],
        [
            "Fallback model readiness",
            f"{_text(fallback.get('status'))}",
            f"checks={_int(fallback.get('checks_passed'))}/{_int(fallback.get('checks_total'))}, "
            f"missing={_text(fallback.get('missing_pinned_artifact'))}",
        ],
        [
            "Model smoke gate",
            f"{_text(smoke.get('status'))}",
            f"warm={_num(smoke.get('warm_client_latency_ms'))} ms, "
            f"cold={_num(smoke.get('cold_client_latency_ms'))} ms; "
            f"scope: {_text(smoke.get('measurement_scope'), limit=160)}",
        ],
    ]
    lines += _table(("Gate", "Status", "Recorded values"), rows)
    lines.append("")
    return lines


def _render_click_loop(results_dir: Path, phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Click-loop latency (full loop vs model-only)", ""]
    data = _load_json(results_dir / "click-loop-jedi-200.json")
    if data is None:
        lines += [
            "Not measured/unavailable: `results/click-loop-jedi-200.json` is missing.",
            "",
        ]
        return lines
    model = _mapping(data.get("model"))
    environment = _mapping(data.get("environment"))
    lines += [
        f"- Artifact: `results/click-loop-jedi-200.json`; "
        f"measured `{_text(data.get('measured'))}`; "
        f"task `{_text(data.get('task'))}`.",
        f"- Model: `{_text(model.get('id'))}`; "
        f"image_max_tokens `{_text(model.get('image_max_tokens'))}`; "
        f"weights `{_text(model.get('weights'), default='not recorded')}`; "
        f"mmproj `{_text(model.get('mmproj'), default='not recorded')}`; "
        f"runtime `{_text(model.get('runtime'), default='not recorded')}`.",
        f"- Environment: GPU `{_text(environment.get('gpu'), default='not recorded')}`; "
        f"session `{_text(environment.get('session'), default='not recorded')}`.",
        f"- Definition: {_text(data.get('definition'), default='not recorded')}",
        "- Confirmation provenance: "
        f"{_text(data.get('confirmation_provenance'), default='not recorded')}",
        "",
    ]
    counter_rows = [
        ["actions_requested", data.get("actions_requested")],
        ["attempts", data.get("attempts")],
        ["successful_clicks", data.get("successful_clicks")],
        ["failed_attempts", data.get("failed_attempts")],
        ["batches", data.get("batches")],
        ["fixture_compose_click_count", data.get("fixture_compose_click_count")],
        ["parse_issues", data.get("parse_issues")],
        ["samples_in_report", data.get("samples_in_report")],
    ]
    lines += _table(("Counter", "Recorded value"), counter_rows)
    lines.append("")

    summary = _mapping(data.get("summary"))
    rows: list[list[Any]] = []
    for key, label in (
        ("click_loop_ms", "Complete click loop (frame capture -> action result after injection)"),
        ("model_only_ms", "Model-only latency (inference; excludes capture/policy/injection)"),
        ("frame_to_dispatch_ms", "Frame to dispatch"),
        ("dispatch_to_result_ms", "Dispatch to result (executor)"),
        ("agent_do_elapsed_ms", "agent.do elapsed (excludes pre-request/post-result)"),
    ):
        entry = _mapping(summary.get(key))
        rows.append(
            [
                label,
                entry.get("n"),
                _num(entry.get("p50_ms")),
                _num(entry.get("p95_ms")),
                _num(entry.get("p99_ms")),
                _num(entry.get("mean_ms")),
                _num(entry.get("min_ms")),
                _num(entry.get("max_ms")),
            ]
        )
    lines += _table(
        ("Metric", "n", "p50 ms", "p95 ms", "p99 ms", "mean ms", "min ms", "max ms"),
        rows,
    )
    lines.append("")
    click_gate = _key(phase2 or {}, "gates", "click_loop", default={})
    click_loop_entry = _mapping(summary.get("click_loop_ms"))
    p50 = click_loop_entry.get("p50_ms")
    p95 = click_loop_entry.get("p95_ms")
    p50_target = click_gate.get("p50_target_ms") if isinstance(click_gate, Mapping) else None
    p95_target = click_gate.get("p95_target_ms") if isinstance(click_gate, Mapping) else None
    p50_status = (
        ("met" if p50 < p50_target else "miss")
        if isinstance(p50, (int, float)) and isinstance(p50_target, (int, float))
        else "not measured"
    )
    p95_status = (
        ("met" if p95 < p95_target else "miss")
        if isinstance(p95, (int, float)) and isinstance(p95_target, (int, float))
        else "not measured"
    )
    lines += [
        "Recorded target comparison (thresholds from `results/phase2-task11.json`):",
        "",
        f"- p50 target `< {_num(p50_target)} ms` vs measured `{_num(p50)} ms` -> **{p50_status}**",
        f"- p95 target `< {_num(p95_target)} ms` vs measured `{_num(p95)} ms` -> **{p95_status}**",
        f"- Recorded gate status `{_text(click_gate.get('status'))}`, "
        f"target_met=`{_bool(click_gate.get('target_met'))}`.",
        "",
    ]

    failed = data.get("failed_attempt_details")
    lines.append("Failed attempts (reported separately, never counted as successful clicks):")
    lines.append("")
    if isinstance(failed, list) and failed:
        failed_rows = []
        for entry in failed:
            if not isinstance(entry, Mapping):
                continue
            failed_rows.append(
                [
                    entry.get("batch"),
                    entry.get("attempt"),
                    _num(entry.get("agent_do_elapsed_ms")),
                    entry.get("agent_error"),
                    entry.get("model_calls"),
                    entry.get("approvals"),
                    entry.get("executed_actions"),
                    _bool(entry.get("success")),
                ]
            )
        lines += _table(
            (
                "Batch",
                "Attempt",
                "agent.do elapsed ms",
                "Error",
                "Model calls",
                "Approvals",
                "Executed actions",
                "Success",
            ),
            failed_rows,
        )
    else:
        lines.append("No failed attempts recorded.")
    lines.append("")
    notes = data.get("notes")
    if isinstance(notes, list) and notes:
        lines.append("Notes recorded in the artifact:")
        lines.append("")
        lines += [f"- {_text(note)}" for note in notes]
        lines.append("")
    return lines


def _grounding_accuracy(mode: Mapping[str, Any]) -> float | None:
    accuracy = mode.get("accuracy")
    if isinstance(accuracy, (int, float)) and not isinstance(accuracy, bool):
        return float(accuracy)
    hits = mode.get("hits")
    total = mode.get("total")
    if isinstance(hits, int) and isinstance(total, int) and total > 0 and 0 <= hits <= total:
        return hits / total
    return None


def _render_grounding(results_dir: Path, phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Grounding (model decision only, not full click-loop)", ""]
    paths = sorted(results_dir.glob("grounding-*.json"))
    if not paths:
        lines += [
            "Not measured/unavailable: no `results/grounding-*.json` reports found.",
            "",
        ]
        return lines
    reports: list[tuple[str, dict[str, Any]]] = []
    for path in paths:
        data = _load_json(path)
        if data is not None:
            reports.append((path.relative_to(results_dir).as_posix(), data))
    if not reports:
        lines += ["Not measured/unavailable: grounding files could not be loaded.", ""]
        return lines

    grounding_gate = _key(phase2 or {}, "gates", "grounding", default={})
    dataset_caveat = (
        grounding_gate.get("dataset_caveat") if isinstance(grounding_gate, Mapping) else None
    )
    scope_note = grounding_gate.get("scope_note") if isinstance(grounding_gate, Mapping) else None
    lines += [
        f"- Scope: all committed grounding files are model-decision-only "
        f"(`scope={_text(reports[0][1].get('scope'))}`), not full click-loop latency.",
        f"- Dataset caveat recorded in `results/phase2-task11.json`: "
        f"{_text(dataset_caveat, default='not recorded')}",
        f"- Scope note recorded in `results/phase2-task11.json`: "
        f"{_text(scope_note, default='not recorded')}",
        "- The committed grounding dataset is 100 locally generated Firefox kiosk pages; "
        "100 consented personal-app screens are not present in committed results.",
        "",
    ]

    metadata_rows = []
    for label, data in reports:
        latency = _mapping(data.get("latency_ms"))
        metadata_rows.append(
            [
                f"`results/{label}`",
                data.get("model_display_name") or data.get("model"),
                data.get("image_max_tokens"),
                data.get("screen_count"),
                data.get("target_count"),
                data.get("status"),
                data.get("scope"),
                data.get("invalid_predictions"),
                latency.get("n"),
                _num(latency.get("p50")),
                _num(latency.get("p95")),
                _bool(data.get("thresholds_met")),
            ]
        )
    lines += _table(
        (
            "Report",
            "Model",
            "Image max tokens",
            "Screens",
            "Targets",
            "Status",
            "Scope",
            "Invalid",
            "Latency n",
            "p50 ms",
            "p95 ms",
            "Thresholds met",
        ),
        metadata_rows,
    )
    lines.append("")

    lines.append("### Grounding modes with computed Wilson 95% intervals")
    lines.append("")
    mode_rows = []
    for label, data in reports:
        modes = _mapping(data.get("modes"))
        for mode_name in sorted(modes):
            mode = modes[mode_name]
            if not isinstance(mode, Mapping):
                continue
            hits = mode.get("hits")
            total = mode.get("total")
            accuracy = _grounding_accuracy(mode)
            computed_ci = (
                _wilson_cell(hits, total)
                if isinstance(hits, int)
                and isinstance(total, int)
                and total >= 0
                and 0 <= hits <= total
                else "not measured"
            )
            recorded = mode.get("wilson95")
            recorded_ci = (
                _wilson_from_pair(recorded[0], recorded[1])
                if isinstance(recorded, list) and len(recorded) == 2
                else "not measured"
            )
            mode_rows.append(
                [
                    f"`results/{label}`",
                    mode_name,
                    f"{_int(hits)}/{_int(total)}"
                    if isinstance(hits, int) and isinstance(total, int)
                    else "not measured",
                    _num(accuracy, 4),
                    computed_ci,
                    recorded_ci,
                ]
            )
    if mode_rows:
        lines += _table(
            (
                "Report",
                "Mode",
                "Hits/total",
                "Accuracy",
                "Wilson 95% (computed)",
                "Wilson 95% (recorded)",
            ),
            mode_rows,
        )
    else:
        lines.append("Not measured: no per-mode entries present.")
    lines.append("")

    lines.append("### Aggregate grounding gates with computed Wilson 95% intervals")
    lines.append("")
    aggregate_rows = []
    for label, data in reports:
        aggregate = _mapping(data.get("aggregate"))
        full = _mapping(aggregate.get("full_screen"))
        crop = _mapping(aggregate.get("crop_only"))
        full_hits, full_total = full.get("hits"), full.get("total")
        crop_hits, crop_total = crop.get("hits"), crop.get("total")
        aggregate_rows.append(
            [
                f"`results/{label}`",
                f"{_int(full_hits)}/{_int(full_total)}"
                if isinstance(full_hits, int) and isinstance(full_total, int)
                else "not measured",
                _num(full.get("accuracy"), 4),
                _wilson_cell(full_hits, full_total)
                if isinstance(full_hits, int)
                and isinstance(full_total, int)
                and 0 <= full_hits <= full_total
                else "not measured",
                _num(full.get("threshold")),
                f"{_int(crop_hits)}/{_int(crop_total)}"
                if isinstance(crop_hits, int) and isinstance(crop_total, int)
                else "not measured",
                _num(crop.get("accuracy"), 4),
                _wilson_cell(crop_hits, crop_total)
                if isinstance(crop_hits, int)
                and isinstance(crop_total, int)
                and 0 <= crop_hits <= crop_total
                else "not measured",
                _num(crop.get("threshold")),
            ]
        )
    lines += _table(
        (
            "Report",
            "Full-screen hits/total",
            "Full-screen acc",
            "Full-screen Wilson 95%",
            "Full-screen threshold",
            "Crop-only hits/total",
            "Crop-only acc",
            "Crop-only Wilson 95%",
            "Crop-only threshold",
        ),
        aggregate_rows,
    )
    lines.append("")

    lines.append("### Category accuracy")
    lines.append("")
    category_rows = []
    for label, data in reports:
        categories = _mapping(data.get("categories"))
        row = [f"`results/{label}`"]
        for category in ("text", "icon", "menu", "small"):
            entry = categories.get(category)
            if isinstance(entry, Mapping):
                accuracy = _grounding_accuracy(entry)
                row.append(_num(accuracy, 4))
            else:
                row.append("not measured")
        category_rows.append(row)
    lines += _table(("Report", "text", "icon", "menu", "small"), category_rows)
    lines.append("")

    ablation = _key(phase2 or {}, "gates", "image_token_ablation", default={})
    lines.append("### Image-token ablation (recorded in phase2-task11.json)")
    lines.append("")
    if not isinstance(ablation, Mapping) or not ablation:
        lines += ["Not measured/unavailable: ablation gate missing.", ""]
    else:
        lines += [
            f"- Model: `{_text(ablation.get('model_id'))}`; "
            f"measured `{_text(ablation.get('measured'))}`; "
            f"selected image_max_tokens: `{_int(ablation.get('selected_image_max_tokens'))}`.",
            "- Selection reason: "
            f"{_text(ablation.get('selection_reason'), default='not recorded')}",
            f"- Scope note: {_text(ablation.get('scope_note'), default='not recorded')}",
            "",
        ]
        cap_rows = []
        caps = ablation.get("caps")
        if isinstance(caps, list):
            for cap in caps:
                if not isinstance(cap, Mapping):
                    continue
                cap_rows.append(
                    [
                        cap.get("image_max_tokens"),
                        _num(cap.get("full_screen_accuracy"), 4),
                        _num(cap.get("crop_only_accuracy"), 4),
                        _num(cap.get("model_decision_p50_ms")),
                        _num(cap.get("model_decision_p95_ms")),
                        cap.get("invalid_predictions"),
                        _bool(cap.get("thresholds_met")),
                        _bool(cap.get("latency_target_met")),
                        cap.get("vram_peak_sampled_mib"),
                        cap.get("report"),
                    ]
                )
        if cap_rows:
            lines += _table(
                (
                    "Cap",
                    "Full-screen acc",
                    "Crop-only acc",
                    "p50 ms",
                    "p95 ms",
                    "Invalid",
                    "Thresholds met",
                    "Latency target met",
                    "Peak VRAM MiB",
                    "Report",
                ),
                cap_rows,
            )
        else:
            lines.append("Not measured: no ablation cap entries present.")
        lines.append("")
    return lines


def _suite_runs(
    data: Mapping[str, Any],
) -> list[tuple[int, float, float, float, float]]:
    """Return (run_index, p95_ms, success_rate, p50_ms, mean_ms) per complete run."""

    tasks = data.get("tasks")
    if not isinstance(tasks, Mapping):
        return []
    run_indices: set[int] = set()
    for task in tasks.values():
        if not isinstance(task, Mapping):
            continue
        records = task.get("records")
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, Mapping) and isinstance(record.get("run"), int):
                run_indices.add(record["run"])
    runs: list[tuple[int, float, float, float, float]] = []
    for run_index in sorted(run_indices):
        latencies: list[float] = []
        successes: list[bool] = []
        complete = True
        for task_name in sorted(tasks):
            task = tasks[task_name]
            records = task.get("records") if isinstance(task, Mapping) else None
            if not isinstance(records, list):
                complete = False
                break
            record = next(
                (
                    candidate
                    for candidate in records
                    if isinstance(candidate, Mapping) and candidate.get("run") == run_index
                ),
                None,
            )
            if record is None:
                complete = False
                break
            latency = record.get("latency_ms")
            if not isinstance(latency, (int, float)) or isinstance(latency, bool):
                complete = False
                break
            latencies.append(float(latency))
            successes.append(_record_success(record))
        if not complete or not latencies:
            continue
        summary = stats.suite_run_summary(latencies, successes)
        latency_stats = metrics.latency_summary(latencies)
        runs.append(
            (
                run_index,
                summary.p95_latency_ms,
                summary.success_rate,
                float(latency_stats["p50"]),
                float(latency_stats["mean"]),
            )
        )
    return runs


def _task_totals(data: Mapping[str, Any]) -> tuple[int, int, list[float]]:
    successes = 0
    total = 0
    latencies: list[float] = []
    tasks = data.get("tasks")
    if not isinstance(tasks, Mapping):
        return (0, 0, [])
    for task in tasks.values():
        if not isinstance(task, Mapping):
            continue
        records = task.get("records")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, Mapping):
                continue
            total += 1
            if _record_success(record):
                successes += 1
            latency = record.get("latency_ms")
            if isinstance(latency, (int, float)) and not isinstance(latency, bool):
                latencies.append(float(latency))
    return successes, total, latencies


def _render_task_runs(results_dir: Path) -> list[str]:
    lines = ["## Task suite runs (committed T06-T10 artifacts)", ""]
    paths = sorted(results_dir.glob("phase2-*-runs.json"))
    if not paths:
        lines += [
            "Not measured/unavailable: no `results/phase2-*-runs.json` artifacts found.",
            "",
        ]
        return lines
    for path in paths:
        data = _load_json(path)
        label = path.relative_to(results_dir).as_posix()
        if data is None:
            lines += [f"Not measured/unavailable: `results/{label}` could not be loaded.", ""]
            continue
        model = _mapping(data.get("model"))
        environment = _mapping(data.get("environment"))
        lines += [
            f"### `results/{label}`",
            "",
            f"- Model: `{_text(model.get('id'))}`; "
            f"weights `{_text(model.get('weights'), default='not recorded')}`; "
            f"mmproj `{_text(model.get('mmproj'), default='not recorded')}`; "
            f"runtime `{_text(model.get('runtime'), default='not recorded')}`; "
            f"image_max_tokens `{_text(model.get('image_max_tokens'))}`.",
            f"- Measured `{_text(data.get('measured'))}`; "
            f"GPU `{_text(environment.get('gpu'), default='not recorded')}`; "
            f"session `{_text(environment.get('session'), default='not recorded')}`; "
            f"peak_sampled_vram_mib `{_text(environment.get('peak_sampled_vram_mib'))}`.",
            "- Confirmation provenance: "
            f"{_text(data.get('confirmation_provenance'), default='not recorded')}",
            "",
        ]
        tasks = _mapping(data.get("tasks"))
        rows: list[list[Any]] = []
        total_successes = 0
        total_runs = 0
        total_latencies: list[float] = []
        total_approvals = 0
        approvals_recorded = False
        total_rescues = 0
        rescue_recorded = False
        for task_name in sorted(tasks):
            task = _mapping(tasks[task_name])
            records = [
                record for record in (task.get("records") or []) if isinstance(record, Mapping)
            ]
            runs = len(records)
            successes = sum(1 for record in records if _record_success(record))
            latencies = [
                float(record["latency_ms"])
                for record in records
                if isinstance(record.get("latency_ms"), (int, float))
                and not isinstance(record.get("latency_ms"), bool)
            ]
            latency_summary = metrics.percentile_summary(latencies) if latencies else None
            approvals = _sum_field(records, "approvals")
            rescues = sum(1 for record in records if record.get("manual_rescue") is True)
            if any("manual_rescue" in record for record in records):
                rescue_recorded = True
            if approvals is not None:
                approvals_recorded = True
                total_approvals += approvals
            total_rescues += rescues
            gate = _mapping(task.get("gate"))
            rows.append(
                [
                    task_name,
                    runs,
                    successes,
                    _num(successes / runs if runs else None, 4),
                    _wilson_cell(successes, runs) if runs else "not measured",
                    _bool(gate.get("passed")),
                    _num(latency_summary["p50"] if latency_summary else None),
                    _num(latency_summary["p95"] if latency_summary else None),
                    approvals,
                    rescues if any("manual_rescue" in record for record in records) else None,
                ]
            )
            total_successes += successes
            total_runs += runs
            total_latencies.extend(latencies)
        total_latency = metrics.percentile_summary(total_latencies) if total_latencies else None
        rows.append(
            [
                "**Total**",
                total_runs,
                total_successes,
                _num(total_successes / total_runs if total_runs else None, 4),
                _wilson_cell(total_successes, total_runs) if total_runs else "not measured",
                "see per-task gates",
                _num(total_latency["p50"] if total_latency else None),
                _num(total_latency["p95"] if total_latency else None),
                total_approvals if approvals_recorded else None,
                total_rescues if rescue_recorded else None,
            ]
        )
        lines += _table(
            (
                "Task",
                "Runs",
                "Successes",
                "Success rate",
                "Wilson 95%",
                "Gate passed",
                "Latency p50 ms",
                "Latency p95 ms",
                "Approvals (separate)",
                "Manual rescues",
            ),
            rows,
        )
        lines += [
            "",
            "Success means the end-state checker passed with agent success and no manual "
            "rescue; approvals are logged separately from manual rescue and are not counted "
            "as success. Wilson intervals describe individual run proportions.",
            "",
        ]

        failed_rows = []
        for task_name in sorted(tasks):
            task = _mapping(tasks[task_name])
            records = [
                record for record in (task.get("records") or []) if isinstance(record, Mapping)
            ]
            failed = [record for record in records if not _record_success(record)]
            if not failed:
                continue
            failed_runs: list[int] = []
            for record in failed:
                run_value = record.get("run")
                if isinstance(run_value, int) and not isinstance(run_value, bool):
                    failed_runs.append(run_value)
            failed_runs.sort()
            errors: list[str] = []
            for record in failed:
                error = _text(
                    record.get("agent_error"), default="no agent_error recorded", limit=140
                )
                if error not in errors:
                    errors.append(error)
            failed_rows.append(
                [
                    task_name,
                    ", ".join(str(run) for run in failed_runs) or "not measured",
                    "; ".join(errors),
                    sum(1 for record in failed if record.get("manual_rescue") is True),
                ]
            )
        lines.append("Failed runs / failed tasks:")
        lines.append("")
        if failed_rows:
            lines += _table(
                (
                    "Failed task",
                    "Failed run numbers",
                    "Unique errors (truncated)",
                    "Manual rescues",
                ),
                failed_rows,
            )
        else:
            lines.append("No failed runs recorded.")
        lines.append("")
    lines.append(
        "These historical comparisons cover T06-T10 only. The local fixture "
        "evaluation reports coverage of all scheduled tasks separately."
    )
    lines.append("")
    return lines


def _render_model_decision(results_dir: Path, phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Model alternative decision (MODEL.md rules)", ""]
    baseline_data = _load_json(results_dir / "phase2-task11-runs.json")
    alternative_data = _load_json(results_dir / "phase2-qwen3-vl-runs.json")
    if baseline_data is None or alternative_data is None:
        lines += [
            "Not measured/unavailable: paired run artifacts "
            "`results/phase2-task11-runs.json` and `results/phase2-qwen3-vl-runs.json` "
            "are both required.",
            "",
        ]
    else:
        baseline_runs = {run[0]: run for run in _suite_runs(baseline_data)}
        alternative_runs = {run[0]: run for run in _suite_runs(alternative_data)}
        common = sorted(set(baseline_runs) & set(alternative_runs))
        base_summaries = [
            stats.SuiteRunSummary(baseline_runs[index][1], baseline_runs[index][2])
            for index in common
        ]
        alt_summaries = [
            stats.SuiteRunSummary(alternative_runs[index][1], alternative_runs[index][2])
            for index in common
        ]
        decision = stats.model_decision(base_summaries, alt_summaries, resamples=10_000, seed=0)
        lines += [
            "- Baseline: `jedi-3b-1080p` (`results/phase2-task11-runs.json`, measured "
            f"`{_text(baseline_data.get('measured'))}`).",
            "- Alternative: `qwen3-vl-4b-instruct` (`results/phase2-qwen3-vl-runs.json`, measured "
            f"`{_text(alternative_data.get('measured'))}`).",
            "- Paired differences are alternative - baseline over complete 5-task suite "
            "runs, paired by run index.",
            "",
        ]
        paired_rows = []
        for index in common:
            base = baseline_runs[index]
            alt = alternative_runs[index]
            rel_diff = (alt[1] - base[1]) / base[1]
            paired_rows.append(
                [
                    index,
                    _num(base[2], 4),
                    _num(alt[2], 4),
                    _num(base[1]),
                    _num(alt[1]),
                    _signed_pct(rel_diff),
                    _signed_pp(alt[2] - base[2]),
                ]
            )
        if paired_rows:
            lines += _table(
                (
                    "Run",
                    "Baseline success rate",
                    "Alternative success rate",
                    "Baseline p95 ms",
                    "Alternative p95 ms",
                    "Relative p95 diff",
                    "Success diff",
                ),
                paired_rows,
            )
        else:
            lines.append("Not measured: no complete paired suite runs found.")
        lines.append("")

        base_succ, base_total, base_lat = _task_totals(baseline_data)
        alt_succ, alt_total, alt_lat = _task_totals(alternative_data)
        log_rows = [
            [
                "Baseline (Jedi)",
                f"{base_succ}/{base_total}",
                _num(base_succ / base_total if base_total else None, 4),
                _wilson_cell(base_succ, base_total) if base_total else "not measured",
                _num(metrics.percentile(base_lat, 50) if base_lat else None),
                _num(metrics.percentile(base_lat, 95) if base_lat else None),
            ],
            [
                "Alternative (Qwen3-VL)",
                f"{alt_succ}/{alt_total}",
                _num(alt_succ / alt_total if alt_total else None, 4),
                _wilson_cell(alt_succ, alt_total) if alt_total else "not measured",
                _num(metrics.percentile(alt_lat, 50) if alt_lat else None),
                _num(metrics.percentile(alt_lat, 95) if alt_lat else None),
            ],
        ]
        lines += _table(
            (
                "Model",
                "Task successes/runs",
                "Success rate",
                "Wilson 95%",
                "Task-run latency p50 ms",
                "Task-run latency p95 ms",
            ),
            log_rows,
        )
        lines.append("")
        lines += [
            f"- Computed decision: **{_text(decision.get('decision'))}** "
            f"(`status={_text(decision.get('status'))}`, "
            f"paired runs={_int(decision.get('n_pairs'))}).",
            "- One-sided 95% upper bound on relative p95 latency difference: "
            f"`{_signed_pct(decision.get('latency_upper95'))}` "
            f"(raw `{_num(decision.get('latency_upper95'), 6)}`; non-inferiority requires "
            f"`< {_signed_pct(decision.get('latency_margin'))}`).",
            f"- One-sided 95% lower bound on success difference: "
            f"`{_signed_pp(decision.get('success_lower95'))}` "
            f"(raw `{_num(decision.get('success_lower95'), 6)}`; non-inferiority requires "
            f"`> {_signed_pp(-(decision.get('success_margin') or 0.0))}`).",
            f"- Non-inferior flags: latency=`{_bool(decision.get('non_inferior_latency'))}`, "
            f"success=`{_bool(decision.get('non_inferior_success'))}`; superiority flags: "
            f"latency=`{_bool(decision.get('superior_latency'))}`, "
            f"success=`{_bool(decision.get('superior_success'))}`.",
            f"- Rule reason: {_text(decision.get('reason'), default='not recorded')}",
            "",
        ]

    recorded = _key(phase2 or {}, "gates", "qwen3_vl_4b_fallback_comparison", default={})
    lines.append("### Recorded historical fallback comparison (phase2-task11.json)")
    lines.append("")
    if not isinstance(recorded, Mapping) or not recorded:
        lines += ["Not measured/unavailable: recorded comparison block missing.", ""]
    else:
        recorded_runs = _mapping(recorded.get("t06_t10_runs"))
        suite_bst = _key(recorded_runs, "suite_5_paired_bootstrap", default={})
        run_bst = _key(recorded_runs, "run_25_paired_bootstrap", default={})
        suite_upper = _text(
            _key(suite_bst, "relative_p95_one_sided_95_upper_pct")
            if isinstance(suite_bst, Mapping)
            else None
        )
        suite_lower = _text(
            _key(suite_bst, "success_diff_one_sided_95_lower_pp")
            if isinstance(suite_bst, Mapping)
            else None
        )
        run_upper = _text(
            _key(run_bst, "relative_p95_one_sided_95_upper_pct")
            if isinstance(run_bst, Mapping)
            else None
        )
        run_lower = _text(
            _key(run_bst, "success_diff_one_sided_95_lower_pp")
            if isinstance(run_bst, Mapping)
            else None
        )
        lines += [
            f"- Baseline `{_text(recorded.get('baseline_model_id'))}`, alternative "
            f"`{_text(recorded.get('model_id'))}`; recorded decision "
            f"**{_text(recorded.get('decision'))}**, status `{_text(recorded.get('status'))}`.",
            "- Measurement scope: "
            f"{_text(recorded.get('measurement_scope'), default='not recorded')}",
            f"- Recorded non-inferiority: latency=`{_bool(recorded.get('non_inferior_latency'))}`, "
            f"success=`{_bool(recorded.get('non_inferior_success'))}`; superiority: "
            f"latency=`{_bool(recorded.get('superior_latency'))}`, "
            f"success=`{_bool(recorded.get('superior_success'))}`.",
            "- Recorded overall rates: "
            f"baseline=`{_num(recorded_runs.get('baseline_overall_success'), 4)}` "
            f"(p50 `{_num(recorded_runs.get('baseline_p50_ms'))}` ms, p95 "
            f"`{_num(recorded_runs.get('baseline_p95_ms'))}` ms), alternative="
            f"`{_num(recorded_runs.get('alternative_overall_success'), 4)}` "
            f"(p50 `{_num(recorded_runs.get('alternative_p50_ms'))}` ms, p95 "
            f"`{_num(recorded_runs.get('alternative_p95_ms'))}` ms).",
            "- Recorded paired bootstrap bounds",
            f"  - `suite_5_paired_bootstrap`: relative p95 upper "
            f"`{suite_upper}%`, success lower `{suite_lower} pp`.",
            f"  - `run_25_paired_bootstrap`: relative p95 upper "
            f"`{run_upper}%`, success lower `{run_lower} pp`.",
            f"- Recorded note: {_text(recorded.get('note'), default='not recorded')}",
            "",
        ]
        if baseline_data is not None:
            base_succ, base_total, _ = _task_totals(baseline_data)
            alt_succ, alt_total, _ = _task_totals(alternative_data or {})
            computed_base = base_succ / base_total if base_total else None
            computed_alt = alt_succ / alt_total if alt_total else None
            rec_base = recorded_runs.get("baseline_overall_success")
            rec_alt = recorded_runs.get("alternative_overall_success")
            mismatches = []
            if (
                isinstance(rec_base, (int, float))
                and computed_base is not None
                and abs(float(rec_base) - computed_base) > 1e-9
            ):
                mismatches.append(
                    f"baseline recorded={_num(rec_base, 4)} vs "
                    f"committed runs={_num(computed_base, 4)}"
                )
            if (
                isinstance(rec_alt, (int, float))
                and computed_alt is not None
                and abs(float(rec_alt) - computed_alt) > 1e-9
            ):
                mismatches.append(
                    f"alternative recorded={_num(rec_alt, 4)} vs "
                    f"committed runs={_num(computed_alt, 4)}"
                )
            if mismatches:
                lines += [
                    "**Consistency limitation:** the historical recorded comparison does not "
                    "match the currently committed paired run files ("
                    + "; ".join(mismatches)
                    + "). The computed decision above uses the committed paired runs; the "
                    "recorded block is retained as historical evidence only.",
                    "",
                ]

    lines.append("### Other models")
    lines.append("")
    gui_owl = _load_json(results_dir / "grounding-gui-owl-1.5-4b-firefox100-t704.json")
    if gui_owl is None:
        lines.append(
            "No committed paired 5-run task-suite artifact exists for other models; "
            "their model-alternative decision is not measured."
        )
    else:
        lines.append(
            "`gui-owl-1.5-4b-instruct` has committed synthetic-screen grounding and "
            "VRAM-soak JSON, but no committed paired 5-run task-suite JSON; its "
            "MODEL.md model-alternative decision is not measured."
        )
    lines.append("")
    return lines


def _render_vram(results_dir: Path) -> list[str]:
    lines = ["## VRAM and 30-minute soak", ""]
    paths = sorted(results_dir.glob("vram-soak*.json"))
    if not paths:
        lines += ["Not measured/unavailable: no `results/vram-soak*.json` files found.", ""]
        return lines
    for path in paths:
        data = _load_json(path)
        label = path.relative_to(results_dir).as_posix()
        lines += [f"### `results/{label}`", ""]
        if data is None:
            lines += ["Not measured/unavailable: could not load JSON.", ""]
            continue
        summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else None
        if summary is not None:
            rows = [
                ["model", summary.get("model")],
                ["context", summary.get("context")],
                ["image_max_tokens", summary.get("image_max_tokens")],
                ["duration_s", summary.get("duration_s")],
                ["samples", summary.get("samples")],
                ["inferences", summary.get("inferences")],
                ["errors", summary.get("errors")],
                ["vram_min_mib", summary.get("vram_min_mib")],
                ["vram_max_mib", summary.get("vram_max_mib")],
                ["vram_first_mib", summary.get("vram_first_mib")],
                ["vram_last_mib", summary.get("vram_last_mib")],
                ["vram_drift_mib", summary.get("vram_drift_mib")],
                ["infer_p50_ms", summary.get("infer_p50_ms")],
                ["infer_max_ms", summary.get("infer_max_ms")],
                ["status", summary.get("status")],
            ]
            lines += _table(("Summary field", "Value"), rows)
            samples = data.get("samples")
            temps = _numeric_values(samples, "temp_c")
            used = _numeric_values(samples, "used_mib")
            infer = _numeric_values(samples, "infer_ms")
            computed_rows = []
            if temps:
                computed_rows.append(
                    [
                        "temperature_c (samples)",
                        len(temps),
                        _num(min(temps)),
                        _num(max(temps)),
                        _num(sum(temps) / len(temps)),
                    ]
                )
            if used:
                used_stats = metrics.percentile_summary(used)
                computed_rows.append(
                    [
                        "used_mib (samples)",
                        used_stats["n"],
                        f"p50={_num(used_stats['p50'])}",
                        f"p95={_num(used_stats['p95'])}",
                        f"min={_num(min(used))}, max={_num(max(used))}",
                    ]
                )
            if infer:
                infer_stats = metrics.percentile_summary(infer)
                computed_rows.append(
                    [
                        "infer_ms (samples)",
                        infer_stats["n"],
                        f"p50={_num(infer_stats['p50'])}",
                        f"p95={_num(infer_stats['p95'])}",
                        f"max={_num(max(infer))}",
                    ]
                )
            if computed_rows:
                lines.append("")
                lines += _table(
                    ("Computed from committed samples", "n", "stat 1", "stat 2", "stat 3"),
                    computed_rows,
                )
        else:
            memory = _mapping(data.get("memory_used_mib"))
            rows = [
                ["measured", data.get("measured")],
                ["gpu", data.get("gpu")],
                ["context", data.get("context")],
                ["duration_s", data.get("duration_s")],
                ["samples", data.get("samples")],
                ["sample_interval_s", data.get("sample_interval_s")],
                ["high_water_gib", data.get("high_water_gib")],
                ["target_gb", data.get("target_gb")],
                ["below_target", data.get("below_target")],
                ["memory_total_mib", data.get("memory_total_mib")],
                ["memory_used_mib.min", memory.get("min")],
                ["memory_used_mib.p50", memory.get("p50")],
                ["memory_used_mib.mean", memory.get("mean")],
                ["memory_used_mib.p95", memory.get("p95")],
                ["memory_used_mib.max", memory.get("max")],
                ["start_utc", data.get("start_utc")],
                ["end_utc", data.get("end_utc")],
            ]
            lines += _table(("Field", "Value"), rows)
        lines.append("")
    lines.append(
        "Component breakdown of total VRAM (weights + projector + KV cache + CUDA runtime) "
        "is only partially recorded; KV cache and CUDA runtime are null/not exposed in "
        "`model-smoke.json` and are marked not measured below."
    )
    lines.append("")
    return lines


def _render_model_smoke(results_dir: Path, phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Model smoke test (pinned Jedi-3B-1080p)", ""]
    data = _load_json(results_dir / "model-smoke.json")
    if data is None:
        lines += ["Not measured/unavailable: `results/model-smoke.json` is missing.", ""]
        return lines
    model = _mapping(data.get("model"))
    smoke = _mapping(data.get("smoke"))
    lines += [
        f"- Measured `{_text(data.get('measured'))}`; status `{_text(data.get('status'))}`.",
        f"- Model `{_text(model.get('id'))}`; repo `{_text(model.get('repo'))}`; "
        f"revision `{_text(model.get('revision'))}`; license `{_text(model.get('license'))}`; "
        f"runtime `{_text(model.get('runtime_version'))}`; prompt convention "
        f"`{_text(model.get('prompt_convention'))}`.",
        f"- Weights `{_text(model.get('weights_file'))}` "
        f"SHA-256 `{_text(model.get('weights_sha256'))}`; "
        f"mmproj `{_text(model.get('mmproj_file'))}` "
        f"SHA-256 `{_text(model.get('mmproj_sha256'))}`.",
        f"- Smoke reason/scope: {_text(smoke.get('reason'), default='not recorded')}",
        f"- Phase 2 recorded measurement scope: "
        f"{_text(_key(phase2 or {}, 'gates', 'task10_model_smoke', 'measurement_scope'), default='not recorded')}",  # noqa: E501
        "",
    ]
    image = _mapping(smoke.get("image"))
    lines += [
        f"- Smoke image: `{_text(image.get('path'), default='not recorded')}` "
        f"({_int(image.get('width'))}x{_int(image.get('height'))}, "
        f"bytes `{_int(image.get('bytes'))}`, sha256 `{_text(image.get('sha256'))}`); "
        "synthetic fixture screenshot, not real desktop capture.",
        "",
    ]
    rows: list[list[Any]] = [
        ["cold_latency_ms", _num(smoke.get("cold_latency_ms"))],
        ["warm_latency_ms", _num(smoke.get("warm_latency_ms"))],
        ["cold_ttft_prompt_eval_ms", _num(smoke.get("cold_ttft_prompt_eval_ms"))],
        ["warm_ttft_prompt_eval_ms", _num(smoke.get("warm_ttft_prompt_eval_ms"))],
        [
            "cold_decode_tokens_per_second",
            _num(smoke.get("cold_decode_tokens_per_second")),
        ],
        [
            "warm_decode_tokens_per_second",
            _num(smoke.get("warm_decode_tokens_per_second")),
        ],
    ]
    timings = _mapping(smoke.get("timings_ms"))
    for phase_name in ("cold", "warm"):
        phase = _mapping(timings.get(phase_name))
        for label, timing_key in (
            ("prompt eval time", "prompt eval time"),
            ("eval time", "eval time"),
            ("total time", "total time"),
        ):
            timing = _mapping(phase.get(timing_key))
            rows.append(
                [
                    f"{phase_name} {label} ms / tokens",
                    f"{_num(timing.get('ms'))} / {_int(timing.get('tokens'))}",
                ]
            )
    lines += _table(("Smoke timing", "Value"), rows)
    lines.append("")

    memory = _mapping(smoke.get("memory_high_water_mb"))
    memory_rows: list[list[Any]] = [
        ["weights (artifact size, MB)", _num(memory.get("weights"), 1)],
        ["projector (artifact size, MB)", _num(memory.get("projector"), 1)],
        ["kv_cache (MB)", _num(memory.get("kv_cache"), 1)],
        ["cuda_runtime (MB)", _num(memory.get("cuda_runtime"), 1)],
        ["total_peak_sampled (MiB)", _int(memory.get("total_peak_sampled"))],
        ["baseline_after_load (MiB)", _int(memory.get("baseline_after_load"))],
        ["note", memory.get("note")],
    ]
    lines += _table(("Memory high-water field", "Value"), memory_rows)
    lines.append("")
    errors = smoke.get("errors")
    lines.append(
        f"- Smoke errors: {_text(errors, default='not measured') if errors else 'none recorded'}."
    )
    lines.append("")
    checks = _mapping(data.get("checks"))
    lines.append("### Checks recorded in model-smoke.json")
    lines.append("")
    check_rows = []
    for name in sorted(checks):
        check = _mapping(checks[name])
        check_rows.append(
            [
                name,
                check.get("command"),
                check.get("passed"),
                check.get("failed"),
                check.get("status"),
            ]
        )
    if check_rows:
        lines += _table(("Check", "Command", "Passed", "Failed", "Status"), check_rows)
    else:
        lines.append("No checks recorded.")
    lines.append("")
    isolation = _mapping(data.get("isolation"))
    lines.append("### Network isolation checks recorded in model-smoke.json")
    lines.append("")
    lines.append(
        f"- Environment: `{_text(isolation.get('environment'), default='not recorded')}`; "
        f"command: `{_text(isolation.get('command'), default='not recorded')}`."
    )
    lines.append("")
    isolation_rows = []
    for unit_key in sorted(k for k in isolation if k.endswith("_unit")):
        unit = isolation.get(unit_key)
        if not isinstance(unit, Mapping):
            continue
        sandboxed = _mapping(unit.get("sandboxed"))
        isolation_rows.append(
            [
                unit_key,
                unit.get("unit"),
                unit.get("isolation_mode"),
                _bool(sandboxed.get("host_tcp")),
                _bool(sandboxed.get("proxy_tcp")),
                sandboxed.get("interfaces"),
                _bool(unit.get("ok")),
            ]
        )
    if isolation_rows:
        lines += _table(
            (
                "Unit artifact",
                "Unit",
                "Isolation mode",
                "Sandbox host TCP",
                "Sandbox proxy TCP",
                "Sandbox interfaces",
                "OK",
            ),
            isolation_rows,
        )
    else:
        lines.append("No isolation unit checks recorded.")
    lines.append("")
    return lines


def _summary_with_suffix(summary: Any, prefix: str) -> list[Any]:
    entry = _mapping(summary)
    return [
        _int(entry.get("n")),
        _num(entry.get(f"{prefix}p50_ms") if prefix else entry.get("p50_ms")),
        _num(entry.get(f"{prefix}p95_ms") if prefix else entry.get("p95_ms")),
        _num(entry.get(f"{prefix}p99_ms") if prefix else entry.get("p99_ms")),
        _num(entry.get(f"{prefix}mean_ms") if prefix else entry.get("mean_ms")),
        _num(entry.get(f"{prefix}min_ms") if prefix else entry.get("min_ms")),
        _num(entry.get(f"{prefix}max_ms") if prefix else entry.get("max_ms")),
    ]


def _render_phase0(results_dir: Path) -> list[str]:
    lines = ["## Phase 0 nested-fixture physical-loop benchmark", ""]
    data = _load_json(results_dir / "phase0" / "bench-physical.json")
    if data is None:
        lines += [
            "Not measured/unavailable: `results/phase0/bench-physical.json` is missing.",
            "",
        ]
        return lines
    environment = _mapping(data.get("environment"))
    provenance = _mapping(data.get("provenance"))
    lines += [
        f"- Mode `{_text(data.get('mode'))}`; ok=`{_bool(data.get('ok'))}`; "
        f"per_iteration_success=`{_text(data.get('per_iteration_success'))}`; "
        f"routine_image_files=`{_bool(data.get('routine_image_files'))}`.",
        f"- Environment timestamp `{_text(environment.get('timestamp_utc'))}`; "
        f"note: {_text(data.get('environment_note'), default='not recorded')}",
        f"- Provenance: compositor `{_text(provenance.get('compositor'))}`; "
        f"input `{_text(provenance.get('input'))}`; loop `{_text(provenance.get('loop'))}`; "
        f"physical_display=`{_bool(provenance.get('physical_display'))}`, "
        f"physical_input_provenance=`{_bool(provenance.get('physical_input_provenance'))}`.",
        f"- Provenance note: {_text(provenance.get('note'), default='not recorded')}",
        "",
    ]
    env_rows: list[list[Any]] = [
        ["cpu_model", environment.get("cpu_model")],
        ["cpu_count", environment.get("cpu_count")],
        ["mem_total_kib", environment.get("mem_total_kib")],
        ["python", environment.get("python")],
        ["kernel", environment.get("kernel")],
        ["git", environment.get("git")],
        ["hyprland", environment.get("hyprland")],
        ["gpu", environment.get("gpu")],
        ["monitors", environment.get("monitors")],
        ["binaries", environment.get("binaries")],
    ]
    lines += _metadata_table(env_rows)
    lines.append("")

    loop = _mapping(data.get("loop"))
    lines.append("### Loop summaries (nested fixture; debug binaries; no trimming)")
    lines.append("")
    loop_rows = []
    for key, label in (
        ("loop_summary", "Complete loop (capture + input/verify)"),
        ("click_summary", "Click iterations"),
        ("type_summary", "Type iterations"),
        ("capture_summary", "Capture step"),
        ("input_summary", "Input step"),
        ("verify_summary", "Verify step"),
    ):
        entry = loop.get(key)
        loop_rows.append([label, *_summary_with_suffix(entry, "")])
    lines += _table(
        ("Metric", "n", "p50 ms", "p95 ms", "p99 ms", "mean ms", "min ms", "max ms"),
        loop_rows,
    )
    lines.append("")
    lines.append(
        f"- click_iterations={_int(loop.get('click_iterations'))}, "
        f"type_iterations={_int(loop.get('type_iterations'))}, "
        f"iterations={_int(loop.get('iterations'))}, successes={_int(loop.get('successes'))}."
    )
    lines.append("")

    gates = _mapping(data.get("gates"))
    lines.append("### Phase 0 gates (nested fixture)")
    lines.append("")
    if gates:
        lines += _metadata_table(sorted(gates.items()))
    else:
        lines.append("Not measured: no gates recorded.")
    lines.append("")

    unchanged = _mapping(data.get("unchanged_screen"))
    fresh = _mapping(unchanged.get("fresh_checks"))
    lines.append("### Unchanged-screen fresh checks and 12 fps sampling")
    lines.append("")
    fresh_rows: list[list[Any]] = [
        ["n", fresh.get("n")],
        ["deadline_ms", fresh.get("deadline_ms")],
        ["all_deadline_met", _bool(fresh.get("all_deadline_met"))],
        ["all_seq_advanced", _bool(fresh.get("all_seq_advanced"))],
        ["all_unchanged_checksum", _bool(fresh.get("all_unchanged_checksum"))],
        ["method", fresh.get("method")],
        [
            "elapsed_summary",
            {
                "n": _key(fresh, "elapsed_summary", "n"),
                "p50_ms": _key(fresh, "elapsed_summary", "p50_ms"),
                "p95_ms": _key(fresh, "elapsed_summary", "p95_ms"),
                "p99_ms": _key(fresh, "elapsed_summary", "p99_ms"),
            }
            if isinstance(fresh.get("elapsed_summary"), Mapping)
            else None,
        ],
    ]
    lines += _table(("Fresh check field", "Value"), fresh_rows)
    lines.append("")
    sampling = _mapping(unchanged.get("sampling"))
    report = _mapping(sampling.get("report"))
    cpu = _mapping(sampling.get("cpu"))
    wakeups = _mapping(sampling.get("unchanged_screen_wakeups"))
    sampling_rows: list[list[Any]] = [
        ["mode", report.get("mode")],
        ["fps_cap", report.get("fps_cap")],
        ["sampling_rate_hz", cpu.get("sampling_rate_hz")],
        ["actual_fps", _num(report.get("actual_fps"), 4)],
        ["frames", report.get("frames")],
        ["nonblank_frames", report.get("nonblank_frames")],
        ["unique_seqs", report.get("unique_seqs")],
        ["errors", report.get("errors")],
        ["deadline_misses", report.get("deadline_misses")],
        ["p50_ms", _num(report.get("p50_ms"))],
        ["p95_ms", _num(report.get("p95_ms"))],
        ["p99_ms", _num(report.get("p99_ms"))],
        ["max_ms", _num(report.get("max_ms"))],
        ["cpu_percent_of_one_core", _num(cpu.get("cpu_percent_of_one_core"), 4)],
        ["cpu_sample_count", cpu.get("sample_count")],
        ["cpu_method", cpu.get("method")],
        ["voluntary_context_switches_per_second", _num(wakeups.get("voluntary_per_second"))],
        ["involuntary_context_switches_per_second", _num(wakeups.get("involuntary_per_second"))],
        ["voluntary_switches_per_frame", _num(wakeups.get("voluntary_switches_per_frame"))],
    ]
    lines += _table(("Sampling field", "Value"), sampling_rows)
    lines += [
        "",
        "Scope limitation: measured in the disposable nested Hyprland fixture with "
        "debug binaries and a dirty git tree; this is not a physical-display or "
        "physical-input measurement.",
        "",
    ]
    return lines


def _flatten_scalar_map(mapping: Mapping[str, Any], prefix: str = "") -> list[tuple[str, Any]]:
    rows: list[tuple[str, Any]] = []
    for key in sorted(mapping):
        value = mapping[key]
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, Mapping):
            rows.extend(_flatten_scalar_map(value, name))
        else:
            rows.append((name, value))
    return rows


def _render_phase1(results_dir: Path) -> list[str]:
    lines = ["## Phase 1 isolation and lifecycle", ""]
    paths = (
        sorted((results_dir / "phase1").glob("*.json")) if (results_dir / "phase1").is_dir() else []
    )
    if not paths:
        lines += [
            "Not measured/unavailable: no `results/phase1/*.json` artifacts found.",
            "",
        ]
        return lines
    for path in paths:
        data = _load_json(path)
        label = path.relative_to(results_dir).as_posix()
        lines += [f"### `results/{label}`", ""]
        if data is None:
            lines += ["Not measured/unavailable: could not load JSON.", ""]
            continue
        rows: list[tuple[str, Any]] = []
        for key in sorted(data):
            value = data[key]
            if isinstance(value, Mapping):
                rows.extend(_flatten_scalar_map(value, key))
            else:
                rows.append((key, value))
        lines += _table(("Field", "Value"), rows)
        lines += [
            "",
            "Scope: disposable nested/fixture session; recorded approvals where present "
            "come from the independent test client, not physical input.",
            "",
        ]
    return lines


def _render_commands(
    results_dir: Path, phase2: dict[str, Any] | None, smoke: dict[str, Any] | None
) -> list[str]:
    lines = ["## Commands and local verification", ""]
    lines += [
        "Regeneration command:",
        "",
        "```bash",
        GENERATE_COMMAND,
        "```",
        "",
        "Targeted evaluation tests:",
        "",
        "```bash",
        "uv run --frozen pytest agent/tests/eval/test_metrics.py "
        "agent/tests/eval/test_stats.py agent/tests/eval/test_report.py -q",
        "```",
        "",
    ]
    lines.append("### Commands recorded in phase1 / model-smoke")
    lines.append("")
    command_rows: list[list[Any]] = []
    if (results_dir / "phase1").is_dir():
        for path in sorted((results_dir / "phase1").glob("*.json")):
            data = _load_json(path)
            if data and isinstance(data.get("command"), str):
                command_rows.append(
                    [f"results/{path.relative_to(results_dir).as_posix()}", data["command"]]
                )
    if smoke is not None:
        checks = _mapping(smoke.get("checks"))
        for name in sorted(checks):
            check = _mapping(checks[name])
            if isinstance(check.get("command"), str):
                command_rows.append([f"model-smoke.json checks.{name}", check["command"]])
        isolation = _mapping(smoke.get("isolation"))
        if isinstance(isolation.get("command"), str):
            command_rows.append(["model-smoke.json isolation", isolation["command"]])
    command_rows.append(
        [
            "phase0 (documented in scripts/bench-physical; not embedded in JSON)",
            "./scripts/bench-physical",
        ]
    )
    lines += _table(("Source", "Command"), command_rows)
    lines.append("")

    checks_data = _key(phase2 or {}, "local_unit_verification", "checks", default=None)
    lines.append("### Local verification commands recorded in phase2-task11.json")
    lines.append("")
    if isinstance(checks_data, list) and checks_data:
        rows = []
        for check in checks_data:
            if not isinstance(check, Mapping):
                continue
            rows.append(
                [
                    check.get("command"),
                    check.get("status"),
                    _text(check.get("detail"), limit=400),
                ]
            )
        lines += _table(("Command", "Status", "Detail (truncated)"), rows)
    else:
        lines.append("Not measured/unavailable: no local verification checks recorded.")
    lines.append("")
    return lines


def _render_not_measured(results_dir: Path, phase2: dict[str, Any] | None) -> list[str]:
    lines = ["## Requested dimensions: measured vs not measured", ""]
    bench = _load_json(results_dir / "phase0" / "bench-physical.json")
    click = _load_json(results_dir / "click-loop-jedi-200.json")
    model_smoke = _load_json(results_dir / "model-smoke.json")
    grounding_gate = _key(phase2 or {}, "gates", "grounding", default={})
    click_gate = _key(phase2 or {}, "gates", "click_loop", default={})

    cpu_percent = _key(bench, "unchanged_screen", "sampling", "cpu", "cpu_percent_of_one_core")
    sampling = _mapping(_key(bench, "unchanged_screen", "sampling"))
    report = _mapping(sampling.get("report"))
    fresh = _mapping(_key(bench, "unchanged_screen", "fresh_checks"))
    fresh_ok = isinstance(fresh, Mapping) and bool(fresh.get("n"))
    frames_ok = isinstance(report, Mapping) and bool(report.get("frames"))
    unchanged_status = (
        f"measured (nested fixture): fresh checks n={_int(fresh.get('n'))}, "
        f"all_deadline_met={_bool(fresh.get('all_deadline_met'))}, "
        f"all_seq_advanced={_bool(fresh.get('all_seq_advanced'))}, "
        f"all_unchanged_checksum={_bool(fresh.get('all_unchanged_checksum'))}; "
        f"sampling frames={_int(report.get('frames'))}, "
        f"errors={_int(report.get('errors'))}, "
        f"unique_seqs={_int(report.get('unique_seqs'))}, "
        f"actual_fps={_num(report.get('actual_fps'), 4)}"
        if fresh_ok or frames_ok
        else "not measured/unavailable"
    )
    cpu_status = (
        f"measured (nested fixture): {_num(cpu_percent, 4)}% of one core at 12 fps sampling"
        if isinstance(cpu_percent, (int, float)) and not isinstance(cpu_percent, bool)
        else "not measured/unavailable"
    )
    click_loop_status = (
        "measured (nested fixture): full click-loop and model-only latencies in "
        "`results/click-loop-jedi-200.json`"
        if click is not None
        else "not measured/unavailable"
    )
    phase2 = _load_json(results_dir / "phase2-task11.json")
    _load_json(results_dir / "model-smoke.json")
    agent_service = _load_json(results_dir / "phase1" / "agent-service.json")
    stop_flag = _key(
        agent_service if agent_service is not None else {},
        "summary",
        "stop_clears_overlay_and_blocks_followup",
    )
    inference_baseline = _load_json(results_dir / "batch15" / "baseline.json") or {}
    inference_measured = inference_baseline.get("status") == "measured"
    vram_status = (
        "total VRAM high-water measured in `results/vram-soak-30min.json` and "
        "`results/vram-soak-gui-owl-1.5-4b-30m.json`; weights/projector artifact sizes "
        "in `results/model-smoke.json`; "
        + (
            "Batch 15 samples total VRAM and logs KV/model/compute buffers; "
            "CUDA-runtime overhead not isolated"
            if inference_measured
            else "KV-cache and CUDA-runtime breakdown not measured"
        )
        if any(results_dir.glob("vram-soak*.json"))
        else "not measured/unavailable"
    )
    memory = _key(model_smoke, "smoke", "memory_high_water_mb", default={})
    kv_cuda = (
        f"kv_cache={_text(memory.get('kv_cache'))}, "
        f"cuda_runtime={_text(memory.get('cuda_runtime'))}"
        if isinstance(memory, Mapping)
        else "not measured"
    )
    weights_mb = _num(memory.get("weights"), 1) if isinstance(memory, Mapping) else "not measured"
    projector_mb = (
        _num(memory.get("projector"), 1) if isinstance(memory, Mapping) else "not measured"
    )
    task11_status = _text(_key(phase2 or {}, "status"))
    rows = [
        [
            "Model-only latency",
            "measured",
            "`click-loop-jedi-200.json` summary.model_only_ms; grounding `latency_ms` "
            "(model decision only); `model-smoke.json` cold/warm client latency.",
        ],
        [
            "Full click-loop latency",
            click_loop_status,
            f"`click-loop-jedi-200.json`; recorded gate status "
            f"`{_text(click_gate.get('status'))}`. Includes capture, model, validation, "
            "policy/confirmation, injection.",
        ],
        [
            "Structured share",
            "not measured/unavailable",
            "No committed JSON counter for the structured-router action share.",
        ],
        [
            "Wrong-target rate",
            "not measured/unavailable",
            "Committed grounding accuracy is synthetic-screen localization accuracy, "
            "not an action wrong-target rate.",
        ],
        ["Silent divergence", "not measured/unavailable", "No committed JSON metric."],
        [
            "Retries",
            "See local fixture evaluation",
            "Attempted trial counters only. Missing counters are unavailable.",
        ],
        ["False refusals", "not measured/unavailable", "No committed JSON metric."],
        [
            "Preemption",
            "not measured/unavailable",
            "Span name `preempt` exists in instrumentation only; no committed preemption samples.",
        ],
        ["CPU at 12 fps", cpu_status, "`phase0/bench-physical.json` unchanged_screen.sampling."],
        [
            "Battery",
            "not measured/unavailable",
            "No battery drain benchmark is committed.",
        ],
        [
            "Unchanged-screen fresh-frame completion",
            unchanged_status,
            "`phase0/bench-physical.json` unchanged_screen.",
        ],
        [
            "Total VRAM: weights + projector + KV + CUDA",
            vram_status,
            "`model-smoke.json` memory_high_water_mb: "
            f"weights={weights_mb} MB, projector={projector_mb} MB, "
            f"breakdown: {kv_cuda}.",
        ],
        [
            "100-screen consented personal-app grounding",
            "not present / not measured",
            "Committed grounding is 100 locally generated Firefox kiosk pages; "
            "dataset caveat: "
            f"{_text(grounding_gate.get('dataset_caveat') if isinstance(grounding_gate, Mapping) else None, default='not recorded')}",  # noqa: E501
        ],
        [
            "Overlay / stop latency",
            "not measured/unavailable",
            f"No overlay or stop latency fields in committed JSON; phase1 behavior flag "
            f"stop_clears_overlay_and_blocks_followup={_bool(stop_flag)}.",
        ],
        [
            "Full 20-task T01-T20 suite",
            "See local fixture evaluation",
            "Historical Phase 2 runs cover T06-T10 only.",
        ],
        [
            "Warm/cold state",
            "measured in model-smoke and Batch 15"
            if inference_measured
            else "measured in model-smoke only",
            "`model-smoke.json` reports cold and warm latency separately. "
            "Batch 15 measures process startup and adjacent warm requests; "
            "disk-cold startup is unmeasured."
            if inference_measured
            else "`model-smoke.json` reports cold and warm latency separately; "
            "click-loop/grounding/soak artifacts do not record cold/warm labels.",
        ],
    ]
    lines += _table(("Dimension", "Status", "Evidence / note"), rows)
    lines.append("")
    lines.append("### Scope and interpretation limitations")
    lines.append("")
    lines += [
        "- Phase 0 and Phase 2 measurements ran in disposable nested Hyprland fixtures, "
        "not on a physical display; Phase 0 explicitly records `physical_display=false` "
        "and `physical_input_provenance=false`, and Phase 0 used debug binaries on a "
        "dirty tree.",
        "- Grounding is on 100 locally generated Firefox kiosk pages; the 100 consented "
        "personal-app screen dataset required by MODEL.md is not present in committed results.",
        "- Grounding latency is model-decision-only and must not be presented as full "
        "click-loop latency; the separate 200-click complete loop in "
        "`click-loop-jedi-200.json` is the end-to-end measurement.",
        "- The Qwen3-VL-4B fallback comparison was measured historically before the compact "
        "GBNF rework and was not rerun; it is a directional decision input, not a "
        "current-model equivalence claim.",
        f"- Phase 2 Task 11 remains recorded status `{task11_status}`; failed tasks/runs "
        "and missed latency targets are reported above and are not silently dropped.",
        "- No direct Skydive benchmark is present in committed results, so this report "
        'makes no "better than Skydive overall" claim.',
        "- `results/dependency-scan.md` records dependency advisories; it is not an agent "
        "performance measurement and is listed in the input manifest.",
        "",
    ]
    return lines


def _render_batch15(results_dir: Path) -> list[str]:
    directory = results_dir / "batch15"
    baseline = _load_json(directory / "baseline.json")
    if baseline is None:
        return []
    lines = ["## Batch 15 isolated inference profiling", ""]
    lines += [
        f"GPU: {_text(_key(baseline, 'hardware', 'gpu', 'name'))} "
        f"({_int(_key(baseline, 'hardware', 'gpu', 'total_mib'))} MiB, "
        f"driver {_text(_key(baseline, 'hardware', 'gpu', 'driver'))}); "
        f"CPU: {_text(_key(baseline, 'hardware', 'cpu'))}; "
        f"RAM: {_text(_key(baseline, 'hardware', 'memory', 'MemTotal'))}.",
        "",
        "The benchmark uses labelled synthetic screenshots and validates proposals without "
        "dispatching actions. Startup is process-to-health with an unflushed OS file cache. "
        "Incomplete or over-budget trials have no comparable latency distribution.",
        "",
    ]
    rows = []
    for name in (
        "baseline",
        "cache-512",
        "kv-q8",
        "ubatch-256",
        "context-4096",
        "flash-off",
        "offload-24",
        "image-512",
        "baseline-repeat",
    ):
        report = _load_json(directory / f"{name}.json") or {}
        summary = report.get("summary", {})
        measured = report.get("status") == "measured" and report.get("budget_exceeded") is False
        rows.append(
            [
                name,
                _text(report.get("status")),
                _int(_key(summary, "grounding_hits")) + "/" + _int(_key(summary, "attempted")),
                _num(_key(summary, "failure_rate"), 3),
                _int(_key(summary, "not_attempted")),
                _num(report.get("startup_ms"), 0),
                *(
                    _num(_key(summary, "wall_ms_including_failures", p), 0)
                    if measured
                    else "not measured"
                    for p in ("p50", "p95", "p99")
                ),
                _int(report.get("vram_high_water_mib_sampled")),
                _int(_key(summary, "context_tokens_high_water")),
            ]
        )
    lines += _table(
        (
            "Profile",
            "Status",
            "Hits/attempted",
            "Failure fraction",
            "Unattempted",
            "Startup ms",
            "p50 ms",
            "p95 ms",
            "p99 ms",
            "Peak VRAM MiB",
            "Context peak",
        ),
        rows,
    )
    lines += [
        "",
        "See [Batch 15 results](results/batch15/README.md) for warm repeats, prompt and "
        "generation timing, memory/accuracy trade-offs, GPU diagnostics and reproducibility. "
        "These model-only comparisons do not establish full-task non-inferiority.",
        "",
    ]
    return lines


def _render_batch20(results_dir: Path) -> list[str]:
    from skynet_agent.eval.suite_report import summarize

    directory = results_dir / "batch20"
    if not (directory / "legacy.json").is_file():
        return []
    lines = ["## Batch 20 isolated evaluation", ""]
    for suite in ("legacy", "workflow"):
        primary = directory / f"{suite}.json"
        if not primary.is_file():
            continue
        paths = [primary]
        if suite == "legacy" and (directory / "vm.json").is_file():
            paths.append(directory / "vm.json")
        data = summarize(paths, suite)
        lines += [
            f"### {suite.capitalize()} · {data['status']}",
            "",
            f"**{data['successes']}/{data['attempts']}** observed passes across "
            f"{data['planned']} scheduled slots. {data['flaky']} tasks had mixed outcomes. "
            f"{data['checker_passes']} independent checks passed. "
            f"{data['manual_rescues']} manual rescues. {data['approvals']} policy approvals.",
            "",
        ]
        if ci := data["wilson95"]:
            lines += [f"Observed success Wilson 95% interval **{ci[0]:.1%}–{ci[1]:.1%}**.", ""]
        if latency := data["latency_ms"]:
            lines += [
                f"Request-to-result latency over {latency['n']} trials in ms "
                f"(p50 / p95 / p99) **{latency['p50']:.1f} / {latency['p95']:.1f} / "
                f"{latency['p99']:.1f}**.",
                "",
            ]
            if bounds := latency.get("bootstrap95"):
                intervals = " / ".join(
                    f"{bounds[key][0]:.1f}–{bounds[key][1]:.1f}" for key in ("p50", "p95", "p99")
                )
                lines += [f"Trial bootstrap 95% intervals in ms **{intervals}**.", ""]
        metrics = data["metrics"]
        counters = metrics["reported_counters"]
        lines += [
            f"{metrics['model_calls']} model calls. The server reported "
            f"{counters['reported_prompt_tokens']} prompt and "
            f"{counters['reported_completion_tokens']} completion tokens. "
            f"Usage was complete for {metrics['complete_usage_trials']}/{data['planned']} slots. "
            f"Model recovery succeeded on {counters['recovery_successes']}/"
            f"{counters['recovery_attempts']} recorded recovery attempts.",
            "",
            "Gate conditions unmet · " + ", ".join(f"`{reason}`" for reason in data["reasons"])
            if data["reasons"]
            else "All gate conditions met.",
            "",
            "| Task | Passes / attempts / planned | Wilson 95% | Mixed |",
            "|---|---:|---:|---:|",
        ]
        for task, row in data["tasks"].items():
            ci = row["wilson95"]
            interval = f"{ci[0]:.1%}–{ci[1]:.1%}" if ci else "—"
            lines.append(
                f"| {task} | {row['successes']} / {row['attempts']} / {row['planned']} "
                f"| {interval} | {'yes' if row['flaky'] else '—'} |"
            )
        lines += [
            "",
            "Outcomes · "
            + ", ".join(f"`{kind}` ({count})" for kind, count in sorted(data["outcomes"].items())),
            "",
        ]
        for lane in data["lanes"]:
            vram = lane["vram"]
            host = lane["host"]
            device = vram["device"]
            description = (
                f"{device['name']}, driver {device['driver']}, sampled peak "
                f"{vram['peak_mib']} MiB over {vram['samples']} samples "
                f"({vram['sample_errors']} sampling errors)"
                if device
                else f"{host['virtualization']} lane, no NVIDIA VRAM samples"
            )
            model = host["model"]
            lines += [
                f"- [{lane['file']}](results/batch20/{lane['file']}) · {description}. "
                f"Kernel `{host['kernel']}`, build `{host['build_profile']}`. "
                f"Model evidence `{model['status']}`.",
            ]
        lines += ["", "[Commands and diagnosis](results/batch20/commands.md).", ""]
    return lines


def generate_report(results_dir: Path) -> str:
    """Render the full deterministic RESULTS.md text for ``results_dir``."""

    phase2 = _load_json(results_dir / "phase2-task11.json")
    smoke = _load_json(results_dir / "model-smoke.json")
    lines: list[str] = []
    lines += _render_header()
    lines += _render_local_suites(results_dir)
    lines += _render_batch20(results_dir)
    lines += _render_inputs(results_dir)
    lines += _render_phase2_overview(phase2)
    lines += _render_click_loop(results_dir, phase2)
    lines += _render_grounding(results_dir, phase2)
    lines += _render_task_runs(results_dir)
    lines += _render_model_decision(results_dir, phase2)
    lines += _render_vram(results_dir)
    lines += _render_batch15(results_dir)
    lines += _render_model_smoke(results_dir, phase2)
    lines += _render_phase0(results_dir)
    lines += _render_phase1(results_dir)
    lines += _render_commands(results_dir, phase2, smoke)
    lines += _render_not_measured(results_dir, phase2)
    return re.sub(r'/home/[^/\s`"]+(?=/)', "~", "\n".join(lines)).rstrip() + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="skynet_agent.eval.report",
        description="Generate deterministic RESULTS.md from committed result JSON.",
    )
    parser.add_argument(
        "--results",
        type=Path,
        default=Path("results"),
        help="Directory containing committed result JSON (default: results)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("RESULTS.md"),
        help="Output Markdown path, or '-' for stdout (default: RESULTS.md)",
    )
    args = parser.parse_args(argv)
    report = generate_report(args.results)
    if str(args.out) == "-":
        print(report, end="")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
    return 0


__all__ = ["GENERATE_COMMAND", "generate_report", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
