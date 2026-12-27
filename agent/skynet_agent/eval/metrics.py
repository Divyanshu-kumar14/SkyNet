"""Latency/resource metrics and monotonic span instrumentation.

Percentiles use the nearest-rank method over *all* samples. Nothing is trimmed,
winsorized, or dropped as an outlier; callers that want a trimmed statistic must
do so explicitly and report it as a separate metric.

Spans are monotonic-time intervals tagged with the Task 18 span names and
correlation IDs (request/action/frame). The same span names and schema are used by the Rust
daemon metrics module so Python and Rust spans can be joined by correlation ID.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

SPAN_NAMES: tuple[str, ...] = (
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


def _validate_values(values: Sequence[float]) -> list[float]:
    if not values:
        raise ValueError("at least one sample is required; an empty metric is not measured")
    numeric: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("metric samples must be real numbers")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("metric samples must be finite")
        numeric.append(number)
    return numeric


def _validate_percentile(p: float) -> float:
    if isinstance(p, bool) or not isinstance(p, (int, float)):
        raise TypeError("percentile p must be a number")
    value = float(p)
    if not math.isfinite(value) or not 0.0 < value <= 100.0:
        raise ValueError("percentile p must be in (0, 100]")
    return value


def _sorted_percentile(ordered: Sequence[float], p: float) -> float:
    if not ordered:
        raise ValueError("at least one sample is required; an empty metric is not measured")
    fraction = _validate_percentile(p) / 100.0
    rank = max(1, math.ceil(fraction * len(ordered)))
    return float(ordered[min(rank - 1, len(ordered) - 1)])


def percentile(values: Sequence[float], p: float) -> float:
    """Return the nearest-rank p-th percentile of all samples.

    ``p`` is a percentage in ``(0, 100]``. Empty or non-finite input raises
    instead of silently returning a missing value, and no samples are trimmed.
    """

    ordered = sorted(_validate_values(values))
    return _sorted_percentile(ordered, p)


def p50(values: Sequence[float]) -> float:
    return percentile(values, 50.0)


def p95(values: Sequence[float]) -> float:
    return percentile(values, 95.0)


def p99(values: Sequence[float]) -> float:
    return percentile(values, 99.0)


def percentile_summary(values: Sequence[float]) -> dict[str, int | float]:
    """Return ``n``, ``p50``, ``p95`` and ``p99`` over all samples."""

    ordered = sorted(_validate_values(values))
    return {
        "n": len(ordered),
        "p50": _sorted_percentile(ordered, 50.0),
        "p95": _sorted_percentile(ordered, 95.0),
        "p99": _sorted_percentile(ordered, 99.0),
    }


def latency_summary(values: Sequence[float]) -> dict[str, int | float]:
    """Return n/min/mean/max plus p50/p95/p99 for latency samples (in ms)."""

    ordered = sorted(_validate_values(values))
    return {
        "n": len(ordered),
        "min": ordered[0],
        "p50": _sorted_percentile(ordered, 50.0),
        "p95": _sorted_percentile(ordered, 95.0),
        "p99": _sorted_percentile(ordered, 99.0),
        "max": ordered[-1],
        "mean": sum(ordered) / len(ordered),
    }


@dataclass(frozen=True)
class Span:
    """One completed monotonic span."""

    name: str
    start_ns: int
    end_ns: int
    span_id: str = ""
    request_id: str | None = None
    action_id: str | None = None
    frame_id: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.name not in SPAN_NAMES:
            raise ValueError(f"unknown span name {self.name!r}; expected one of {SPAN_NAMES}")
        if isinstance(self.start_ns, bool) or isinstance(self.end_ns, bool):
            raise TypeError("span timestamps must be integer nanoseconds")
        if self.end_ns < self.start_ns:
            raise ValueError("span end_ns must be >= start_ns")

    @property
    def duration_ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1_000_000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_id": self.span_id,
            "name": self.name,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ms": self.duration_ms,
            "request_id": self.request_id,
            "action_id": self.action_id,
            "frame_id": self.frame_id,
            "attributes": dict(self.attributes),
        }


@dataclass
class ActiveSpan:
    """Mutable handle yielded by :meth:`SpanRecorder.span`."""

    name: str
    start_ns: int
    request_id: str | None = None
    action_id: str | None = None
    frame_id: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)


class SpanRecorder:
    """Collect monotonic spans with correlation IDs, without background I/O."""

    def __init__(self, clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock_ns = clock_ns
        self._spans: list[Span] = []
        self._counter = 0

    @property
    def spans(self) -> tuple[Span, ...]:
        return tuple(self._spans)

    @contextmanager
    def span(
        self,
        name: str,
        *,
        request_id: str | None = None,
        action_id: str | None = None,
        frame_id: str | None = None,
        **attributes: Any,
    ) -> Iterator[ActiveSpan]:
        if name not in SPAN_NAMES:
            raise ValueError(f"unknown span name {name!r}; expected one of {SPAN_NAMES}")
        handle = ActiveSpan(
            name=name,
            start_ns=int(self._clock_ns()),
            request_id=request_id,
            action_id=action_id,
            frame_id=frame_id,
            attributes=dict(attributes),
        )
        try:
            yield handle
        except BaseException as error:
            handle.attributes.setdefault("error", type(error).__name__)
            raise
        finally:
            end_ns = int(self._clock_ns())
            self._counter += 1
            self._spans.append(
                Span(
                    name=handle.name,
                    start_ns=handle.start_ns,
                    end_ns=end_ns,
                    span_id=f"span-{self._counter}",
                    request_id=handle.request_id,
                    action_id=handle.action_id,
                    frame_id=handle.frame_id,
                    attributes=dict(handle.attributes),
                )
            )

    def bind_frame(self, frame_id: str, action_id: str, request_id: str | None) -> None:
        """Attach the wire IDs once the daemon has replied to the proposal."""
        for index, span in enumerate(self._spans):
            if span.frame_id == frame_id and span.action_id is None:
                self._spans[index] = replace(span, action_id=action_id, request_id=request_id)

    def export(self) -> list[dict[str, Any]]:
        return [span.to_dict() for span in self._spans]

    def clear(self) -> None:
        self._spans.clear()
        self._counter = 0


def spans_by_name(spans: Sequence[Span]) -> dict[str, list[Span]]:
    grouped: dict[str, list[Span]] = {}
    for span in spans:
        grouped.setdefault(span.name, []).append(span)
    return grouped


def span_latency_summary(spans: Sequence[Span]) -> dict[str, dict[str, int | float]]:
    """Per-stage nearest-rank summaries, including measured application settling."""

    summary: dict[str, dict[str, int | float]] = {}
    for name in SPAN_NAMES:
        group = [span for span in spans if span.name == name]
        if group:
            summary[name] = percentile_summary([span.duration_ms for span in group])
    settling = [
        float(span.attributes["initial_settle_ms"]) + float(span.attributes["settle_poll_ms"])
        for span in spans
        if span.name == "verify"
        and "initial_settle_ms" in span.attributes
        and "settle_poll_ms" in span.attributes
    ]
    if settling:
        summary["settling"] = percentile_summary(settling)
    return summary


def perception_to_action_ms(spans: Sequence[Span]) -> list[float]:
    """Capture start to successful daemon action acknowledgement, on the agent clock."""
    captures = [span for span in spans if span.name == "capture" and span.frame_id is not None]
    values = []
    for dispatch in spans:
        if dispatch.name != "dispatch" or dispatch.attributes.get("ok") is not True:
            continue
        matching = [
            capture
            for capture in captures
            if capture.frame_id == dispatch.frame_id and capture.end_ns <= dispatch.start_ns
        ]
        if matching:
            start_ns = max(capture.start_ns for capture in matching)
            values.append((dispatch.end_ns - start_ns) / 1_000_000.0)
    return values


def model_only_latency_ms(spans: Sequence[Span]) -> list[float]:
    """Model-call durations including preparation, admission and transport."""

    return [span.duration_ms for span in spans if span.name == "model"]


def click_loop_latency_ms(spans: Sequence[Span]) -> list[float]:
    """Return per-action capture-start to inject-end durations in milliseconds.

    Only actions with both a ``capture`` span and an ``inject`` span are
    included; incomplete actions are not fabricated. Post-injection
    ``verify``/``policy`` spans are excluded, matching the model-only vs
    complete click-loop distinction in MODEL.md.
    """

    by_action: dict[tuple[str, str, str], list[Span]] = {}
    for span in spans:
        if span.action_id is not None:
            key = (span.request_id or "", span.action_id, span.frame_id or "")
            by_action.setdefault(key, []).append(span)
    values: list[float] = []
    for action_id in sorted(by_action):
        group = by_action[action_id]
        captures = [span for span in group if span.name == "capture"]
        injects = [
            span
            for span in group
            if span.name == "inject" and span.attributes.get("ok") is not False
        ]
        if not captures or not injects:
            continue
        start_ns = min(span.start_ns for span in captures)
        end_ns = max(span.end_ns for span in injects)
        if end_ns >= start_ns:
            values.append((end_ns - start_ns) / 1_000_000.0)
    return values


__all__ = [
    "SPAN_NAMES",
    "ActiveSpan",
    "Span",
    "SpanRecorder",
    "click_loop_latency_ms",
    "latency_summary",
    "model_only_latency_ms",
    "p50",
    "p95",
    "p99",
    "percentile",
    "percentile_summary",
    "perception_to_action_ms",
    "span_latency_summary",
    "spans_by_name",
]
