"""Unit tests for nearest-rank percentiles and monotonic span metrics."""

from __future__ import annotations

import pytest

from skynet_agent.eval import metrics


def test_percentile_known_odd_and_even_samples() -> None:
    assert metrics.percentile([10, 20, 30, 40, 50], 50) == 30.0
    assert metrics.percentile([1, 2, 3, 4], 50) == 2.0
    assert metrics.p50([1, 2, 3, 4]) == 2.0
    assert metrics.p95([1, 2, 3, 4]) == 4.0
    assert metrics.p99([1, 2, 3, 4]) == 4.0


def test_percentile_summary_returns_known_p50_p95_p99_and_n() -> None:
    values = [95.0, 1.0, 99.0, 50.0, 2.0, 100.0]
    summary = metrics.percentile_summary(values)
    assert summary == {
        "n": 6,
        "p50": 50.0,
        "p95": 100.0,
        "p99": 100.0,
    }
    assert metrics.percentile_summary([5, 10, 15, 20, 25]) == {
        "n": 5,
        "p50": 15.0,
        "p95": 25.0,
        "p99": 25.0,
    }


def test_percentile_uses_nearest_rank_without_trimming_outliers() -> None:
    # The 100 ms outlier must remain the p95/p99; nothing is trimmed.
    values = [1.0, 2.0, 3.0, 4.0, 100.0]
    assert metrics.percentile(values, 50) == 3.0
    assert metrics.percentile(values, 95) == 100.0
    assert metrics.percentile(values, 99) == 100.0
    assert metrics.percentile(values, 100) == 100.0
    assert metrics.latency_summary(values) == {
        "n": 5,
        "min": 1.0,
        "p50": 3.0,
        "p95": 100.0,
        "p99": 100.0,
        "max": 100.0,
        "mean": 22.0,
    }


def test_percentile_rejects_empty_invalid_and_nonfinite_inputs() -> None:
    with pytest.raises(ValueError):
        metrics.percentile([], 50)
    with pytest.raises(ValueError):
        metrics.percentile([1.0], 0)
    with pytest.raises(ValueError):
        metrics.percentile([1.0], 101)
    with pytest.raises(ValueError):
        metrics.percentile([1.0], float("nan"))
    with pytest.raises(ValueError):
        metrics.percentile([float("inf")], 50)
    with pytest.raises(TypeError):
        metrics.percentile(["1"], 50)  # type: ignore[list-item]


def test_span_names_match_task18_interface() -> None:
    assert metrics.SPAN_NAMES == (
        "capture",
        "preprocess",
        "model",
        "validate",
        "policy",
        "inject",
        "verify",
        "preempt",
        "structured",
        "route",
        "dispatch",
        "interaction",
    )


def test_span_recorder_uses_monotonic_clock_and_correlation_ids() -> None:
    ticks = iter([1_000_000, 3_000_000, 3_100_000, 8_000_000, 8_100_000, 9_000_000])
    recorder = metrics.SpanRecorder(clock_ns=lambda: next(ticks))

    with recorder.span(
        "capture",
        request_id="req-1",
        action_id="act-1",
        frame_id="frame-1",
        seq=7,
    ):
        pass
    with recorder.span(
        "model",
        request_id="req-1",
        action_id="act-1",
        frame_id="frame-1",
        retries=0,
    ):
        pass
    with recorder.span("inject", request_id="req-1", action_id="act-1", frame_id="frame-1"):
        pass

    assert [span.name for span in recorder.spans] == ["capture", "model", "inject"]
    capture, model, inject = recorder.spans
    assert capture.duration_ms == 2.0
    assert model.duration_ms == 4.9
    assert inject.duration_ms == 0.9
    assert capture.request_id == "req-1"
    assert capture.action_id == "act-1"
    assert capture.frame_id == "frame-1"
    assert capture.attributes == {"seq": 7}
    assert recorder.export()[1]["span_id"] == "span-2"

    assert metrics.model_only_latency_ms(recorder.spans) == [4.9]
    assert metrics.click_loop_latency_ms(recorder.spans) == [8.0]
    assert metrics.span_latency_summary(recorder.spans) == {
        "capture": {"n": 1, "p50": 2.0, "p95": 2.0, "p99": 2.0},
        "model": {"n": 1, "p50": 4.9, "p95": 4.9, "p99": 4.9},
        "inject": {"n": 1, "p50": 0.9, "p95": 0.9, "p99": 0.9},
    }


def test_settling_summary_uses_only_measured_verification_spans() -> None:
    spans = [
        metrics.Span("verify", 0, 1, attributes={"initial_settle_ms": 200, "settle_poll_ms": 70}),
        metrics.Span("verify", 1, 2),
        metrics.Span("verify", 2, 3, attributes={"initial_settle_ms": 200, "settle_poll_ms": 0}),
    ]
    assert metrics.span_latency_summary(spans)["settling"] == {
        "n": 2,
        "p50": 200.0,
        "p95": 270.0,
        "p99": 270.0,
    }


def test_span_recorder_records_exception_and_rejects_unknown_span() -> None:
    ticks = iter([10, 25])
    recorder = metrics.SpanRecorder(clock_ns=lambda: next(ticks))
    with pytest.raises(RuntimeError):
        with recorder.span("model", request_id="r"):
            raise RuntimeError("boom")
    assert len(recorder.spans) == 1
    assert recorder.spans[0].duration_ms == 15 / 1_000_000.0
    assert recorder.spans[0].attributes["error"] == "RuntimeError"
    with pytest.raises(ValueError):
        with recorder.span("not-a-span"):
            pass


def test_click_loop_requires_capture_and_inject_and_excludes_verify() -> None:
    spans = [
        metrics.Span("capture", 0, 1_000_000, action_id="a"),
        metrics.Span("policy", 1_000_000, 2_000_000, action_id="a"),
        metrics.Span("inject", 2_000_000, 3_000_000, action_id="a"),
        metrics.Span("verify", 3_000_000, 20_000_000, action_id="a"),
        metrics.Span("model", 1_000_000, 2_000_000, action_id="b"),
    ]
    assert metrics.model_only_latency_ms(spans) == [1.0]
    assert metrics.click_loop_latency_ms(spans) == [3.0]
    assert metrics.spans_by_name(spans)["inject"][0].duration_ms == 1.0


def test_perception_to_action_only_matches_prior_successful_dispatch():
    spans = [
        metrics.Span("capture", 0, 1_000_000, frame_id="1"),
        metrics.Span("dispatch", 2_000_000, 3_000_000, frame_id="1", attributes={"ok": True}),
        metrics.Span("dispatch", 4_000_000, 5_000_000, frame_id="1", attributes={"ok": False}),
        metrics.Span("dispatch", 6_000_000, 7_000_000, frame_id="2", attributes={"ok": True}),
        metrics.Span("capture", 8_000_000, 9_000_000, frame_id="2"),
    ]
    assert metrics.perception_to_action_ms(spans) == [3.0]


def test_click_loop_rejects_unrelated_and_failed_dispatches() -> None:
    spans = [
        metrics.Span("capture", 0, 1, request_id="r", action_id="a", frame_id="4"),
        metrics.Span("inject", 2, 3, request_id="other", action_id="a", frame_id="4"),
        metrics.Span("inject", 4, 5, request_id="r", action_id="a", frame_id="5"),
        metrics.Span(
            "inject", 6, 7, request_id="r", action_id="a", frame_id="4", attributes={"ok": False}
        ),
    ]
    assert metrics.click_loop_latency_ms(spans) == []
