"""Unit tests for Wilson intervals, paired bootstrap, and MODEL.md decisions."""

from __future__ import annotations

import pytest

from skynet_agent.eval import stats


def test_wilson_interval_matches_committed_grounding_values() -> None:
    assert stats.wilson_interval(100, 100) == pytest.approx((0.963005, 1.0), abs=1e-6)
    assert stats.wilson_interval(98, 100) == pytest.approx((0.929987, 0.994498), abs=1e-6)
    assert stats.wilson_interval(59, 100) == pytest.approx((0.492013, 0.681328), abs=1e-6)
    assert stats.wilson_interval(92, 100) == pytest.approx((0.850017, 0.958907), abs=1e-6)
    assert stats.wilson_interval(195, 200) == pytest.approx((0.942821, 0.989275), abs=1e-6)


def test_wilson_interval_edge_cases_and_validation() -> None:
    assert stats.wilson_interval(0, 0) == (0.0, 1.0)
    low, high = stats.wilson_interval(0, 10)
    assert low == 0.0
    assert 0.0 < high < 0.5
    low, high = stats.wilson_interval(10, 10)
    assert 0.5 < low < 1.0
    assert high == 1.0
    # Larger samples give narrower intervals.
    low_small, high_small = stats.wilson_interval(5, 10)
    low_large, high_large = stats.wilson_interval(50, 100)
    assert (high_large - low_large) < (high_small - low_small)
    with pytest.raises(ValueError):
        stats.wilson_interval(-1, 10)
    with pytest.raises(ValueError):
        stats.wilson_interval(11, 10)
    with pytest.raises(ValueError):
        stats.wilson_interval(1, -1)
    with pytest.raises(ValueError):
        stats.wilson_interval(1, 10, confidence=1.0)


def test_paired_bootstrap_is_deterministic_and_reports_one_sided_bounds() -> None:
    diffs = [-0.10, 0.05, 0.02, 0.20, 0.01]
    first = stats.paired_bootstrap_ci(diffs, resamples=500, seed=7)
    second = stats.paired_bootstrap_ci(diffs, resamples=500, seed=7)
    assert first == second
    assert first.n == 5
    assert first.mean == pytest.approx(0.036)
    assert first.lower_one_sided <= first.mean <= first.upper_one_sided
    assert first.two_sided_lower <= first.upper_one_sided
    assert first.two_sided_lower <= first.lower_one_sided
    assert first.upper_one_sided <= first.two_sided_upper
    assert first.to_dict()["seed"] == 7

    constant = stats.paired_bootstrap_ci([0.05, 0.05, 0.05, 0.05, 0.05], resamples=100, seed=0)
    assert constant.lower_one_sided == pytest.approx(0.05)
    assert constant.upper_one_sided == pytest.approx(0.05)

    with pytest.raises(ValueError):
        stats.paired_bootstrap_ci([])
    with pytest.raises(ValueError):
        stats.paired_bootstrap_ci([1.0], resamples=0)
    with pytest.raises(ValueError):
        stats.paired_bootstrap_ci([float("nan")])


def test_decision_rule_latency_non_inferiority_and_success_superiority() -> None:
    # Non-inferior latency (< +10%) and non-inferior success (> -5 pp) but no
    # superiority on either axis: retain the simpler baseline.
    result = stats.decide_from_bounds(latency_upper95=0.05, success_lower95=-0.02)
    assert result["decision"] == "retain_baseline"
    assert result["status"] == "inconclusive_no_superiority"
    assert result["non_inferior_latency"] is True
    assert result["non_inferior_success"] is True
    assert result["superior_latency"] is False
    assert result["superior_success"] is False

    # Require superiority on at least one axis while the other stays non-inferior.
    superior_latency = stats.decide_from_bounds(latency_upper95=-0.001, success_lower95=-0.02)
    assert superior_latency["decision"] == "replace_with_alternative"
    assert superior_latency["superior_latency"] is True
    assert superior_latency["superior_success"] is False

    superior_success = stats.decide_from_bounds(latency_upper95=0.05, success_lower95=0.001)
    assert superior_success["decision"] == "replace_with_alternative"
    assert superior_success["superior_latency"] is False
    assert superior_success["superior_success"] is True


def test_decision_rule_strict_boundaries_and_crossing_margins_retain_baseline() -> None:
    # Exactly on the non-inferiority margins is not "< +10%" or "> -5 pp".
    at_latency_margin = stats.decide_from_bounds(latency_upper95=0.10, success_lower95=0.01)
    assert at_latency_margin["decision"] == "retain_baseline"
    assert at_latency_margin["non_inferior_latency"] is False
    assert at_latency_margin["status"] == "non_inferiority_failed"

    at_success_margin = stats.decide_from_bounds(latency_upper95=-0.01, success_lower95=-0.05)
    assert at_success_margin["decision"] == "retain_baseline"
    assert at_success_margin["non_inferior_success"] is False

    # Superior on one axis but the other axis crosses the margin: retain baseline.
    latency_better_success_crosses = stats.decide_from_bounds(
        latency_upper95=-0.05, success_lower95=-0.06
    )
    assert latency_better_success_crosses["decision"] == "retain_baseline"
    assert latency_better_success_crosses["non_inferior_success"] is False

    success_better_latency_crosses = stats.decide_from_bounds(
        latency_upper95=0.11, success_lower95=0.20
    )
    assert success_better_latency_crosses["decision"] == "retain_baseline"
    assert success_better_latency_crosses["non_inferior_latency"] is False

    # CI crossing zero for superiority (lower < 0 < upper) is inconclusive.
    crossing = stats.decide_from_bounds(latency_upper95=0.04, success_lower95=-0.01)
    assert crossing["decision"] == "retain_baseline"
    assert crossing["status"] == "inconclusive_no_superiority"


def test_model_decision_with_synthetic_runs_replaces_only_when_rule_met() -> None:
    baseline = [stats.SuiteRunSummary(1000.0, 0.8) for _ in range(5)]

    equal = stats.model_decision(
        baseline,
        [stats.SuiteRunSummary(1000.0, 0.8) for _ in range(5)],
        resamples=500,
    )
    assert equal["decision"] == "retain_baseline"
    assert equal["status"] == "inconclusive_no_superiority"

    latency_winner = stats.model_decision(
        baseline,
        [stats.SuiteRunSummary(800.0, 0.8) for _ in range(5)],
        resamples=500,
    )
    assert latency_winner["decision"] == "replace_with_alternative"
    assert latency_winner["superior_latency"] is True
    assert latency_winner["latency_upper95"] == pytest.approx(-0.2)
    assert latency_winner["success_lower95"] == pytest.approx(0.0)

    success_winner = stats.model_decision(
        baseline,
        [stats.SuiteRunSummary(1000.0, 0.9) for _ in range(5)],
        resamples=500,
    )
    assert success_winner["decision"] == "replace_with_alternative"
    assert success_winner["superior_success"] is True
    assert success_winner["success_lower95"] == pytest.approx(0.1)
    assert success_winner["latency_upper95"] == pytest.approx(0.0)

    latency_loser = stats.model_decision(
        baseline,
        [stats.SuiteRunSummary(1200.0, 0.8) for _ in range(5)],
        resamples=500,
    )
    assert latency_loser["decision"] == "retain_baseline"
    assert latency_loser["non_inferior_latency"] is False
    assert latency_loser["latency_upper95"] == pytest.approx(0.2)

    success_loser = stats.model_decision(
        baseline,
        [stats.SuiteRunSummary(1000.0, 0.5) for _ in range(5)],
        resamples=500,
    )
    assert success_loser["decision"] == "retain_baseline"
    assert success_loser["non_inferior_success"] is False
    assert success_loser["success_lower95"] == pytest.approx(-0.3)


def test_model_decision_insufficient_runs_and_crossing_ci_keep_baseline() -> None:
    too_few = stats.model_decision(
        [stats.SuiteRunSummary(1000.0, 0.8) for _ in range(4)],
        [stats.SuiteRunSummary(500.0, 1.0) for _ in range(4)],
        resamples=500,
    )
    assert too_few["decision"] == "retain_baseline"
    assert too_few["status"] == "insufficient_runs"
    assert too_few["latency_upper95"] is None
    assert too_few["success_lower95"] is None

    mismatched = stats.model_decision(
        [stats.SuiteRunSummary(1000.0, 0.8) for _ in range(5)],
        [stats.SuiteRunSummary(500.0, 1.0) for _ in range(4)],
    )
    assert mismatched["decision"] == "retain_baseline"
    assert mismatched["status"] == "invalid_pairing"

    # Mixed per-run latency differences straddle the +10% margin.
    crossing = stats.model_decision(
        [stats.SuiteRunSummary(1000.0, 0.8) for _ in range(5)],
        [
            stats.SuiteRunSummary(900.0, 0.8),
            stats.SuiteRunSummary(1200.0, 0.8),
            stats.SuiteRunSummary(900.0, 0.8),
            stats.SuiteRunSummary(1200.0, 0.8),
            stats.SuiteRunSummary(900.0, 0.8),
        ],
        resamples=2000,
        seed=0,
    )
    assert crossing["latency_upper95"] >= 0.10
    assert crossing["decision"] == "retain_baseline"
    assert crossing["non_inferior_latency"] is False


def test_suite_run_summary_and_relative_differences() -> None:
    summary = stats.suite_run_summary(
        [100.0, 200.0, 300.0, 400.0, 500.0], [True, False, True, True, False]
    )
    assert summary.p95_latency_ms == 500.0
    assert summary.success_rate == pytest.approx(0.6)
    diffs = stats.relative_p95_differences([1000.0, 1000.0], [1100.0, 900.0])
    assert diffs == pytest.approx([0.1, -0.1])
    assert stats.success_differences([0.4, 0.6], [0.5, 0.5]) == pytest.approx([0.1, -0.1])
    with pytest.raises(ValueError):
        stats.relative_p95_differences([0.0], [1.0])
