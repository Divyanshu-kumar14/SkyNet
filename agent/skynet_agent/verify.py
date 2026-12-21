"""Post-action verification: deterministic predicates first, frame diff fallback."""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from skynet_agent.action import Expectation, Target
from skynet_agent.observe import ImageBuffer, ObservationPacket


@dataclass(frozen=True)
class WindowClass:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("WindowClass predicate requires a non-empty class")


@dataclass(frozen=True)
class TitleContains:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise ValueError("TitleContains predicate requires non-empty text")


@dataclass(frozen=True)
class Workspace:
    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or self.value < 1:
            raise ValueError("Workspace predicate requires a positive integer")


@dataclass(frozen=True)
class FixtureState:
    """Expected fixture state: either the trusted ``fixture_state`` label or a mapping subset."""

    value: str | Mapping[str, Any]

    def __post_init__(self) -> None:
        if isinstance(self.value, str):
            if not self.value.strip():
                raise ValueError("FixtureState predicate requires non-empty text")
        elif isinstance(self.value, Mapping):
            if not self.value:
                raise ValueError("FixtureState mapping must not be empty")
        else:
            raise ValueError("FixtureState value must be a string or mapping")


@dataclass(frozen=True)
class FrameStable:
    """Screenshot-diff fallback predicate.

    By default the fresh frame must differ from the pre-action frame by at
    least ``min_changed_fraction``. Set ``require_change=False`` to require
    only that the frame stays below ``max_changed_fraction``.
    """

    require_change: bool = True
    min_changed_fraction: float = 0.01
    max_changed_fraction: float = 1.0
    threshold: int = 8

    def __post_init__(self) -> None:
        if type(self.require_change) is not bool:
            raise ValueError("require_change must be a boolean")
        for label, value in (
            ("min_changed_fraction", self.min_changed_fraction),
            ("max_changed_fraction", self.max_changed_fraction),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{label} must be a number within 0..1")
        if not 0.0 <= self.min_changed_fraction <= 1.0:
            raise ValueError("min_changed_fraction must be within 0..1")
        if not 0.0 <= self.max_changed_fraction <= 1.0:
            raise ValueError("max_changed_fraction must be within 0..1")
        if self.min_changed_fraction > self.max_changed_fraction:
            raise ValueError("min_changed_fraction must not exceed max_changed_fraction")
        if type(self.threshold) is not int or not 0 <= self.threshold <= 255:
            raise ValueError("threshold must be within 0..255")


type Expect = WindowClass | TitleContains | Workspace | FixtureState | FrameStable


@dataclass(frozen=True)
class Verified:
    reason: str = "verified"
    predicates: tuple[str, ...] = ()
    approval: bool = False
    manual_rescue: bool = False


@dataclass(frozen=True)
class Mismatch:
    reason: str
    predicates: tuple[str, ...] = ()
    approval: bool = False
    manual_rescue: bool = False


@dataclass(frozen=True)
class Unknown:
    reason: str
    predicates: tuple[str, ...] = ()
    approval: bool = False
    manual_rescue: bool = False


type VerifierResult = Verified | Mismatch | Unknown


@dataclass(frozen=True)
class ActionReceipt:
    action_id: str
    action: str
    effect: str
    observation_seq: int
    target: Target | Mapping[str, Any]
    daemon_result: Mapping[str, Any] = field(default_factory=dict)
    before_image: ImageBuffer | bytes | None = None
    approval: bool = False
    manual_rescue: bool = False
    expects: Sequence[Expect] = ()


def expectations_from_wire(expectation: Expectation | None) -> tuple[Expect, ...]:
    """Map strict wire expectations to verifier predicates in stable order."""

    if expectation is None:
        return ()
    expects: list[Expect] = []
    if expectation.active_window_class is not None:
        expects.append(WindowClass(expectation.active_window_class))
    if expectation.title_contains is not None:
        expects.append(TitleContains(expectation.title_contains))
    if expectation.workspace is not None:
        expects.append(Workspace(expectation.workspace))
    if expectation.fixture_state is not None:
        expects.append(FixtureState(expectation.fixture_state))
    return tuple(expects)


def expects_from_payload(value: Any) -> tuple[Expect, ...]:
    """Parse optional task expectations supplied to ``agent.do``."""

    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise ValueError("expect must be an object")
    allowed = {
        "active_window_class",
        "window_class",
        "title_contains",
        "workspace",
        "fixture_state",
        "frame_stable",
    }
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"unknown expectation fields: {', '.join(unknown)}")
    if "active_window_class" in value and "window_class" in value:
        raise ValueError("specify only one of active_window_class or window_class")
    expects: list[Expect] = []
    if "active_window_class" in value:
        expects.append(WindowClass(value["active_window_class"]))
    elif "window_class" in value:
        expects.append(WindowClass(value["window_class"]))
    if "title_contains" in value:
        expects.append(TitleContains(value["title_contains"]))
    if "workspace" in value:
        expects.append(Workspace(value["workspace"]))
    if "fixture_state" in value:
        expects.append(FixtureState(value["fixture_state"]))
    if "frame_stable" in value:
        frame = value["frame_stable"]
        if frame is True:
            expects.append(FrameStable())
        elif isinstance(frame, Mapping):
            allowed_frame = {
                "require_change",
                "min_changed_fraction",
                "max_changed_fraction",
                "threshold",
            }
            unknown_frame = sorted(set(frame) - allowed_frame)
            if unknown_frame:
                raise ValueError(f"unknown frame_stable fields: {', '.join(unknown_frame)}")
            expects.append(FrameStable(**dict(frame)))
        elif frame is not False:
            raise ValueError("frame_stable must be a boolean or object")
    if not expects:
        raise ValueError("expect must contain at least one predicate")
    return tuple(expects)


def _fresh_context(fresh_observation: ObservationPacket | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(fresh_observation, ObservationPacket):
        return fresh_observation.context
    context = fresh_observation.get("context")
    if isinstance(context, Mapping):
        return context
    return fresh_observation


def _fresh_image(
    fresh_observation: ObservationPacket | Mapping[str, Any],
) -> ImageBuffer | bytes | None:
    if isinstance(fresh_observation, ObservationPacket):
        return fresh_observation.image
    image = fresh_observation.get("image")
    if isinstance(image, (ImageBuffer, bytes, bytearray, memoryview)):
        return bytes(image) if not isinstance(image, ImageBuffer) else image
    return None


def _to_image_buffer(value: ImageBuffer | bytes | None) -> ImageBuffer | None:
    if value is None:
        return None
    if isinstance(value, ImageBuffer):
        return value
    try:
        with Image.open(io.BytesIO(value)) as opened:
            rgb = opened.convert("RGB")
    except Exception:
        return None
    return ImageBuffer(
        data=rgb.tobytes(),
        width=rgb.width,
        height=rgb.height,
        stride=rgb.width * 3,
        format="RGB",
    )


def _lookup_fixture_value(fixture_state: Any, expected: str) -> tuple[bool, Any]:
    if isinstance(fixture_state, str):
        return fixture_state == expected, fixture_state
    if isinstance(fixture_state, Mapping):
        for key in ("fixture_state", "state"):
            if key in fixture_state:
                return fixture_state[key] == expected, fixture_state[key]
        return False, None
    return False, None


def _equal_leaf(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return bool(actual == expected)


def _approx_match(actual: Any, approx: Any, tolerance: Any) -> bool:
    return (
        not isinstance(actual, bool)
        and isinstance(actual, (int, float))
        and not isinstance(approx, bool)
        and isinstance(approx, (int, float))
        and not isinstance(tolerance, bool)
        and isinstance(tolerance, (int, float))
        and tolerance >= 0
        and abs(float(actual) - float(approx)) <= float(tolerance) + 1e-9
    )


def _satisfied_fixture_paths(
    actual: Any, expected: Any, prefix: str = "fixture_state"
) -> list[str]:
    """Report satisfied leaves of a nested fixture expectation, never overall success."""

    if isinstance(expected, Mapping):
        if set(expected) == {"approx", "tolerance"}:
            matched = _approx_match(actual, expected.get("approx"), expected.get("tolerance"))
            return [prefix] if matched else []
        if not isinstance(actual, Mapping):
            return []
        satisfied: list[str] = []
        for key, value in expected.items():
            if key in actual:
                satisfied.extend(_satisfied_fixture_paths(actual[key], value, f"{prefix}.{key}"))
        return satisfied
    if _equal_leaf(actual, expected):
        return [prefix]
    return []


def _mapping_subset_matches(actual: Any, expected: Mapping[str, Any]) -> tuple[bool, str | None]:
    if not isinstance(actual, Mapping):
        return False, "fixture state is not an object"
    for key, expected_value in expected.items():
        if key not in actual:
            return False, f"fixture state missing key {key!r}"
        value = actual[key]
        if isinstance(expected_value, Mapping) and set(expected_value) == {"approx", "tolerance"}:
            approx = expected_value.get("approx")
            tolerance = expected_value.get("tolerance")
            if (
                isinstance(approx, bool)
                or not isinstance(approx, (int, float))
                or isinstance(tolerance, bool)
                or not isinstance(tolerance, (int, float))
                or tolerance < 0
            ):
                return False, f"fixture state {key!r} has an invalid approx descriptor"
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or abs(float(value) - float(approx)) > float(tolerance) + 1e-9
            ):
                return (
                    False,
                    f"fixture state {key!r}={value!r}, expected {approx} ± {tolerance}",
                )
        elif isinstance(expected_value, Mapping):
            nested_ok, nested_error = _mapping_subset_matches(value, expected_value)
            if not nested_ok:
                return False, nested_error
        elif not _equal_leaf(value, expected_value):
            return False, f"fixture state {key!r}={value!r}, expected {expected_value!r}"
    return True, None


class Verifier:
    """Deterministic state checks with an in-memory screenshot-diff fallback."""

    def check(
        self,
        receipt: ActionReceipt,
        fresh_observation: ObservationPacket | Mapping[str, Any],
        fixture_state: Any,
    ) -> VerifierResult:
        expects = tuple(receipt.expects)
        approval = bool(receipt.approval)
        manual = bool(receipt.manual_rescue)
        if not expects:
            return Unknown(
                "no verification expectations supplied",
                approval=approval,
                manual_rescue=manual,
            )

        context = _fresh_context(fresh_observation)
        active = context.get("active")
        active_map = active if isinstance(active, Mapping) else None
        deterministic = tuple(expect for expect in expects if not isinstance(expect, FrameStable))
        frame_expects = tuple(expect for expect in expects if isinstance(expect, FrameStable))

        verified_predicates: list[str] = []
        unknown_reason: str | None = None
        for predicate in deterministic:
            if isinstance(predicate, WindowClass):
                if active_map is None or not isinstance(active_map.get("class"), str):
                    unknown_reason = "active window class is unavailable"
                    continue
                actual = str(active_map.get("class") or "")
                if actual.lower() != predicate.value.lower():
                    return Mismatch(
                        f"window_class: expected {predicate.value!r}, got {actual!r}",
                        predicates=tuple(verified_predicates),
                        approval=approval,
                        manual_rescue=manual,
                    )
                verified_predicates.append("window_class")
            elif isinstance(predicate, TitleContains):
                if active_map is None or "title" not in active_map:
                    unknown_reason = "active window title is unavailable"
                    continue
                actual_title = str(active_map.get("title") or "")
                if predicate.value not in actual_title:
                    return Mismatch(
                        f"title_contains: expected {predicate.value!r} in {actual_title!r}",
                        predicates=tuple(verified_predicates),
                        approval=approval,
                        manual_rescue=manual,
                    )
                verified_predicates.append("title_contains")
            elif isinstance(predicate, Workspace):
                actual_ws = active_map.get("workspace") if active_map is not None else None
                if actual_ws == predicate.value:
                    verified_predicates.append("workspace")
                    continue
                monitors = context.get("monitors")
                matched_monitor = False
                if isinstance(monitors, list):
                    for monitor in monitors:
                        if (
                            isinstance(monitor, Mapping)
                            and monitor.get("focused")
                            and monitor.get("active_workspace") == predicate.value
                        ):
                            matched_monitor = True
                            break
                if matched_monitor:
                    verified_predicates.append("workspace")
                    continue
                if actual_ws is None and not isinstance(monitors, list):
                    unknown_reason = "workspace state is unavailable"
                    continue
                return Mismatch(
                    f"workspace: expected {predicate.value}, got {actual_ws!r}",
                    predicates=tuple(verified_predicates),
                    approval=approval,
                    manual_rescue=manual,
                )
            elif isinstance(predicate, FixtureState):
                if fixture_state is None:
                    unknown_reason = "fresh fixture state is unavailable"
                    continue
                if isinstance(predicate.value, str):
                    matched, actual = _lookup_fixture_value(fixture_state, predicate.value)
                    if not matched:
                        if actual is None:
                            unknown_reason = "fixture_state label is unavailable"
                            continue
                        return Mismatch(
                            f"fixture_state: expected {predicate.value!r}, got {actual!r}",
                            predicates=tuple(verified_predicates),
                            approval=approval,
                            manual_rescue=manual,
                        )
                else:
                    matched, error = _mapping_subset_matches(fixture_state, predicate.value)
                    verified_predicates.extend(
                        _satisfied_fixture_paths(fixture_state, predicate.value)
                    )
                    if not matched:
                        if error and "missing key" in error:
                            unknown_reason = error
                            continue
                        return Mismatch(
                            f"fixture_state: {error}",
                            predicates=tuple(verified_predicates),
                            approval=approval,
                            manual_rescue=manual,
                        )
                verified_predicates.append("fixture_state")

        if deterministic and unknown_reason is None:
            return Verified(
                "deterministic predicates verified",
                predicates=tuple(verified_predicates),
                approval=approval,
                manual_rescue=manual,
            )
        if deterministic and unknown_reason is not None and not frame_expects:
            return Unknown(
                unknown_reason,
                predicates=tuple(verified_predicates),
                approval=approval,
                manual_rescue=manual,
            )

        # Screenshot diff fallback runs only when deterministic predicates are
        # absent or cannot be evaluated.
        if frame_expects:
            before = _to_image_buffer(receipt.before_image)
            fresh = _to_image_buffer(_fresh_image(fresh_observation))
            if before is None or fresh is None:
                return Unknown(
                    "frame images unavailable for screenshot diff",
                    predicates=tuple(verified_predicates),
                    approval=approval,
                    manual_rescue=manual,
                )
            changed = before.changed_fraction(fresh, threshold=frame_expects[0].threshold)
            for frame_predicate in frame_expects:
                if (
                    frame_predicate.require_change
                    and changed < frame_predicate.min_changed_fraction
                ):
                    return Mismatch(
                        f"frame_stable: changed fraction {changed:.4f} below "
                        f"minimum {frame_predicate.min_changed_fraction:.4f}",
                        predicates=tuple(verified_predicates),
                        approval=approval,
                        manual_rescue=manual,
                    )
                if changed > frame_predicate.max_changed_fraction:
                    return Mismatch(
                        f"frame_stable: changed fraction {changed:.4f} above "
                        f"maximum {frame_predicate.max_changed_fraction:.4f}",
                        predicates=tuple(verified_predicates),
                        approval=approval,
                        manual_rescue=manual,
                    )
            verified_predicates.append("frame_stable")
            return Verified(
                "screenshot diff fallback verified",
                predicates=tuple(verified_predicates),
                approval=approval,
                manual_rescue=manual,
            )

        return (
            Unknown(
                unknown_reason or "no verification predicates could be evaluated",
                predicates=tuple(verified_predicates),
                approval=approval,
                manual_rescue=manual,
            )
            if unknown_reason
            else Verified(
                "verified",
                predicates=tuple(verified_predicates),
                approval=approval,
                manual_rescue=manual,
            )
        )


__all__ = [
    "ActionReceipt",
    "Expect",
    "FixtureState",
    "FrameStable",
    "Mismatch",
    "TitleContains",
    "Unknown",
    "Verified",
    "Verifier",
    "VerifierResult",
    "WindowClass",
    "Workspace",
    "expectations_from_wire",
    "expects_from_payload",
]
