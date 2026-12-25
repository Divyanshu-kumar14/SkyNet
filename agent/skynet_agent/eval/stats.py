"""Confidence intervals and the MODEL.md model-alternative decision rules.

Notation follows MODEL.md: paired differences are ``alternative - baseline``.
``wilson_interval`` describes an individual run proportion (not a paired
difference). Paired latency/success comparisons use a deterministic paired
bootstrap and one-sided 95% confidence bounds.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

from skynet_agent.eval import metrics

WILSON_Z_95 = 1.96
LATENCY_NON_INFERIORITY_MARGIN = 0.10
SUCCESS_NON_INFERIORITY_MARGIN = 0.05
DEFAULT_MIN_RUNS = 5
DEFAULT_RESAMPLES = 10_000
DEFAULT_CONFIDENCE = 0.95


def wilson_interval(
    successes: int,
    n: int,
    *,
    confidence: float = 0.95,
    z: float | None = None,
) -> tuple[float, float]:
    """Wilson score interval for an individual proportion ``successes / n``.

    The 95% default uses ``z = 1.96`` to match the committed
    ``scripts/label-grounding`` reports. ``n == 0`` is uninformative and returns
    ``(0.0, 1.0)`` rather than inventing a point estimate. Wilson intervals are
    for individual run proportions, not paired differences.
    """

    if isinstance(successes, bool) or not isinstance(successes, int):
        raise TypeError("successes must be an integer")
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError("n must be an integer")
    if n < 0:
        raise ValueError("n must be >= 0")
    if successes < 0 or successes > n:
        raise ValueError("successes must satisfy 0 <= successes <= n")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    if n == 0:
        return (0.0, 1.0)
    if z is None:
        z = (
            WILSON_Z_95
            if math.isclose(confidence, 0.95, rel_tol=0.0, abs_tol=1e-12)
            else NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
        )
    if not math.isfinite(z) or z <= 0:
        raise ValueError("z must be a positive finite number")
    p = successes / n
    z2 = z * z
    denominator = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denominator
    half_width = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n) / denominator
    lower = max(0.0, center - half_width)
    upper = min(1.0, center + half_width)
    return (lower, upper)


@dataclass(frozen=True)
class BootstrapCI:
    """Percentile bootstrap interval for the mean paired difference."""

    n: int
    mean: float
    lower_one_sided: float
    upper_one_sided: float
    two_sided_lower: float
    two_sided_upper: float
    confidence: float
    resamples: int
    seed: int

    def to_dict(self) -> dict[str, int | float]:
        return {
            "n": self.n,
            "mean": self.mean,
            "lower_one_sided": self.lower_one_sided,
            "upper_one_sided": self.upper_one_sided,
            "two_sided_lower": self.two_sided_lower,
            "two_sided_upper": self.two_sided_upper,
            "confidence": self.confidence,
            "resamples": self.resamples,
            "seed": self.seed,
        }


def _quantile(ordered: Sequence[float], probability: float) -> float:
    if not ordered:
        raise ValueError("quantile requires at least one value")
    if not 0.0 <= probability <= 1.0:
        raise ValueError("probability must be in [0, 1]")
    if len(ordered) == 1:
        return float(ordered[0])
    position = probability * (len(ordered) - 1)
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return float(ordered[lower_index])
    weight = position - lower_index
    return float(ordered[lower_index] * (1.0 - weight) + ordered[upper_index] * weight)


def paired_bootstrap_ci(
    differences: Sequence[float],
    *,
    confidence: float = DEFAULT_CONFIDENCE,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = 0,
) -> BootstrapCI:
    """Deterministic paired bootstrap for the mean of paired differences.

    ``lower_one_sided`` is the ``1 - confidence`` quantile and
    ``upper_one_sided`` is the ``confidence`` quantile of the bootstrap mean
    distribution; these are the one-sided 95% bounds used by MODEL.md.
    """

    if not differences:
        raise ValueError("at least one paired difference is required")
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError("resamples must be a positive integer")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an integer")
    values: list[float] = []
    for value in differences:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("paired differences must be real numbers")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("paired differences must be finite")
        values.append(number)

    n = len(values)
    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += values[rng.randrange(n)]
        boot_means.append(total / n)
    boot_means.sort()
    alpha = 1.0 - confidence
    return BootstrapCI(
        n=n,
        mean=sum(values) / n,
        lower_one_sided=_quantile(boot_means, alpha),
        upper_one_sided=_quantile(boot_means, confidence),
        two_sided_lower=_quantile(boot_means, alpha / 2.0),
        two_sided_upper=_quantile(boot_means, 1.0 - alpha / 2.0),
        confidence=confidence,
        resamples=resamples,
        seed=seed,
    )


def relative_p95_differences(
    baseline_p95_ms: Sequence[float],
    alternative_p95_ms: Sequence[float],
) -> list[float]:
    """Paired relative differences ``(alternative - baseline) / baseline``."""

    if len(baseline_p95_ms) != len(alternative_p95_ms):
        raise ValueError("baseline and alternative must have the same number of runs")
    if not baseline_p95_ms:
        raise ValueError("at least one paired run is required")
    differences: list[float] = []
    for base, alt in zip(baseline_p95_ms, alternative_p95_ms, strict=True):
        base_value = float(base)
        alt_value = float(alt)
        if not math.isfinite(base_value) or not math.isfinite(alt_value):
            raise ValueError("latencies must be finite")
        if base_value <= 0.0:
            raise ValueError("baseline latency must be > 0")
        differences.append((alt_value - base_value) / base_value)
    return differences


def success_differences(
    baseline_success_rate: Sequence[float],
    alternative_success_rate: Sequence[float],
) -> list[float]:
    """Paired success differences in proportion units (``-0.05 == -5 pp``)."""

    if len(baseline_success_rate) != len(alternative_success_rate):
        raise ValueError("baseline and alternative must have the same number of runs")
    if not baseline_success_rate:
        raise ValueError("at least one paired run is required")
    differences: list[float] = []
    for base, alt in zip(baseline_success_rate, alternative_success_rate, strict=True):
        base_value = float(base)
        alt_value = float(alt)
        if not 0.0 <= base_value <= 1.0 or not 0.0 <= alt_value <= 1.0:
            raise ValueError("success rates must be in [0, 1]")
        differences.append(alt_value - base_value)
    return differences


def decide_from_bounds(
    *,
    latency_upper95: float,
    success_lower95: float,
    latency_margin: float = LATENCY_NON_INFERIORITY_MARGIN,
    success_margin: float = SUCCESS_NON_INFERIORITY_MARGIN,
) -> dict[str, Any]:
    """Apply the MODEL.md directional CI rule to already-computed CI bounds.

    Non-inferiority: ``latency_upper95 < +latency_margin`` and
    ``success_lower95 > -success_margin``. Replacement additionally requires
    superiority on at least one axis (``latency_upper95 < 0`` or
    ``success_lower95 > 0``) while both axes remain non-inferior. Any bound on
    or across a margin retains the simpler baseline.
    """

    for name, value in (
        ("latency_upper95", latency_upper95),
        ("success_lower95", success_lower95),
        ("latency_margin", latency_margin),
        ("success_margin", success_margin),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{name} must be a real number")
        if not math.isfinite(float(value)):
            raise ValueError(f"{name} must be finite")
    if latency_margin <= 0.0 or success_margin <= 0.0:
        raise ValueError("margins must be positive")

    non_inferior_latency = latency_upper95 < latency_margin
    non_inferior_success = success_lower95 > -success_margin
    superior_latency = latency_upper95 < 0.0
    superior_success = success_lower95 > 0.0

    failed: list[str] = []
    if not non_inferior_latency:
        failed.append("latency non-inferiority")
    if not non_inferior_success:
        failed.append("success non-inferiority")

    if failed:
        decision = "retain_baseline"
        status = "non_inferiority_failed"
        reason = (
            f"CI crossed or missed the non-inferiority margin on: {', '.join(failed)}; "
            "retain the simpler baseline."
        )
    elif superior_latency or superior_success:
        decision = "replace_with_alternative"
        status = "superior_and_non_inferior"
        axes = []
        if superior_latency:
            axes.append("relative p95 latency")
        if superior_success:
            axes.append("success")
        reason = (
            f"Non-inferior on both axes with one-sided 95% superiority on {' and '.join(axes)}."
        )
    else:
        decision = "retain_baseline"
        status = "inconclusive_no_superiority"
        reason = (
            "Non-inferior on both axes but neither one-sided 95% bound shows "
            "superiority; retain the simpler baseline."
        )

    return {
        "decision": decision,
        "status": status,
        "replace_baseline": decision == "replace_with_alternative",
        "non_inferior_latency": non_inferior_latency,
        "non_inferior_success": non_inferior_success,
        "superior_latency": superior_latency,
        "superior_success": superior_success,
        "latency_upper95": float(latency_upper95),
        "success_lower95": float(success_lower95),
        "success_lower95_pp": float(success_lower95) * 100.0,
        "latency_margin": float(latency_margin),
        "success_margin": float(success_margin),
        "reason": reason,
    }


@dataclass(frozen=True)
class SuiteRunSummary:
    """One complete suite run summarized for paired model comparison."""

    p95_latency_ms: float
    success_rate: float

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.p95_latency_ms)) or self.p95_latency_ms <= 0.0:
            raise ValueError("p95_latency_ms must be finite and > 0")
        if not math.isfinite(float(self.success_rate)) or not 0.0 <= self.success_rate <= 1.0:
            raise ValueError("success_rate must be in [0, 1]")


def suite_run_summary(
    latencies_ms: Sequence[float],
    successes: Sequence[bool],
) -> SuiteRunSummary:
    """Build a suite-run summary using nearest-rank p95 and run success rate."""

    if not latencies_ms:
        raise ValueError("a suite run requires at least one latency")
    if len(latencies_ms) != len(successes):
        raise ValueError("latencies and successes must have the same length")
    return SuiteRunSummary(
        p95_latency_ms=metrics.percentile(latencies_ms, 95.0),
        success_rate=sum(1 for success in successes if success) / len(successes),
    )


def _coerce_run(item: SuiteRunSummary | Mapping[str, Any]) -> SuiteRunSummary:
    if isinstance(item, SuiteRunSummary):
        return item
    return SuiteRunSummary(
        p95_latency_ms=float(item["p95_latency_ms"]),
        success_rate=float(item["success_rate"]),
    )


def model_decision(
    baseline: Sequence[SuiteRunSummary | Mapping[str, Any]],
    alternative: Sequence[SuiteRunSummary | Mapping[str, Any]],
    *,
    min_runs: int = DEFAULT_MIN_RUNS,
    latency_margin: float = LATENCY_NON_INFERIORITY_MARGIN,
    success_margin: float = SUCCESS_NON_INFERIORITY_MARGIN,
    confidence: float = DEFAULT_CONFIDENCE,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = 0,
) -> dict[str, Any]:
    """Compare an alternative model to the baseline using MODEL.md rules.

    Requires at least ``min_runs`` (default 5) complete paired suite runs.
    Latency is compared by each run's p95 latency relative difference; success
    by each run's success-rate difference (proportion units). Fewer runs,
    mismatched pairing, or bounds crossing a margin retain the baseline.
    """

    if isinstance(min_runs, bool) or not isinstance(min_runs, int) or min_runs < 1:
        raise ValueError("min_runs must be a positive integer")
    baseline_runs = [_coerce_run(item) for item in baseline]
    alternative_runs = [_coerce_run(item) for item in alternative]
    n_pairs = min(len(baseline_runs), len(alternative_runs))
    base_common = {
        "min_runs": min_runs,
        "confidence": confidence,
        "resamples": resamples,
        "seed": seed,
        "latency_margin": float(latency_margin),
        "success_margin": float(success_margin),
        "n_pairs": n_pairs,
        "baseline_runs": len(baseline_runs),
        "alternative_runs": len(alternative_runs),
    }
    if len(baseline_runs) != len(alternative_runs):
        return {
            **base_common,
            "decision": "retain_baseline",
            "status": "invalid_pairing",
            "replace_baseline": False,
            "reason": "baseline and alternative run counts differ; retain baseline.",
            "latency_upper95": None,
            "success_lower95": None,
        }
    if len(baseline_runs) < min_runs:
        return {
            **base_common,
            "decision": "retain_baseline",
            "status": "insufficient_runs",
            "replace_baseline": False,
            "reason": (
                f"{len(baseline_runs)} paired runs < required {min_runs}; "
                "retain baseline and report not measured."
            ),
            "latency_upper95": None,
            "success_lower95": None,
        }

    latency_diffs = relative_p95_differences(
        [run.p95_latency_ms for run in baseline_runs],
        [run.p95_latency_ms for run in alternative_runs],
    )
    success_diffs = success_differences(
        [run.success_rate for run in baseline_runs],
        [run.success_rate for run in alternative_runs],
    )
    latency_ci = paired_bootstrap_ci(
        latency_diffs,
        confidence=confidence,
        resamples=resamples,
        seed=seed,
    )
    success_ci = paired_bootstrap_ci(
        success_diffs,
        confidence=confidence,
        resamples=resamples,
        seed=seed,
    )
    rule = decide_from_bounds(
        latency_upper95=latency_ci.upper_one_sided,
        success_lower95=success_ci.lower_one_sided,
        latency_margin=latency_margin,
        success_margin=success_margin,
    )
    return {
        **base_common,
        **rule,
        "latency_mean_relative_diff": latency_ci.mean,
        "latency_mean_relative_diff_pct": latency_ci.mean * 100.0,
        "success_mean_diff": success_ci.mean,
        "success_mean_diff_pp": success_ci.mean * 100.0,
        "latency_bootstrap": latency_ci.to_dict(),
        "success_bootstrap": success_ci.to_dict(),
        "paired_run_summaries": {
            "baseline": [run.__dict__ for run in baseline_runs],
            "alternative": [run.__dict__ for run in alternative_runs],
        },
    }


evaluate_model_alternative = model_decision


__all__ = [
    "DEFAULT_CONFIDENCE",
    "DEFAULT_MIN_RUNS",
    "DEFAULT_RESAMPLES",
    "LATENCY_NON_INFERIORITY_MARGIN",
    "SUCCESS_NON_INFERIORITY_MARGIN",
    "WILSON_Z_95",
    "BootstrapCI",
    "SuiteRunSummary",
    "decide_from_bounds",
    "evaluate_model_alternative",
    "model_decision",
    "paired_bootstrap_ci",
    "relative_p95_differences",
    "success_differences",
    "suite_run_summary",
    "wilson_interval",
]
