"""Task 11 unit tests for deterministic verification and frame-diff fallback."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from skynet_agent.action import Expectation, Target
from skynet_agent.observe import ImageBuffer, make_observation_packet
from skynet_agent.verify import (
    ActionReceipt,
    FixtureState,
    FrameStable,
    Mismatch,
    TitleContains,
    Unknown,
    Verified,
    Verifier,
    WindowClass,
    Workspace,
    expectations_from_wire,
)


def rgb_image(
    width: int = 8,
    height: int = 8,
    *,
    fill: tuple[int, int, int] = (20, 30, 40),
    pixel: tuple[tuple[int, int], tuple[int, int, int]] | None = None,
) -> ImageBuffer:
    data = bytearray(bytes(fill) * (width * height))
    if pixel is not None:
        (x, y), (red, green, blue) = pixel
        offset = (y * width + x) * 3
        data[offset : offset + 3] = bytes((red, green, blue))
    return ImageBuffer(
        data=bytes(data),
        width=width,
        height=height,
        stride=width * 3,
        format="RGB",
    )


def observation(
    *,
    seq: int = 5,
    active_class: str = "fixture-gui",
    title: str = "SkyNet Fixture — mail",
    workspace: int = 1,
    image: ImageBuffer | None = None,
) -> Any:
    target = Target(kind="window", address="0xabc", observation_seq=seq)
    return make_observation_packet(
        image=image or rgb_image(),
        typed_target=target.model_dump(),
        context={
            "active": {"class": active_class, "title": title, "workspace": workspace},
            "observation": {"target": target.model_dump(), "seq": seq},
        },
        user_instruction="Click Compose",
    )


def receipt(**overrides: Any) -> ActionReceipt:
    payload: dict[str, Any] = {
        "action_id": "act-1",
        "action": "click",
        "effect": "unknown",
        "observation_seq": 4,
        "target": Target(kind="window", address="0xabc", observation_seq=4),
        "daemon_result": {"ok": True, "result": {"decision": "allow"}},
        "before_image": rgb_image(),
        "approval": False,
        "manual_rescue": False,
        "expects": (),
    }
    payload.update(overrides)
    return ActionReceipt(**payload)


def test_deterministic_predicates_verified_before_frame_diff() -> None:
    verifier = Verifier()
    result = verifier.check(
        receipt(
            expects=(
                WindowClass("fixture-gui"),
                TitleContains("mail"),
                Workspace(1),
                FrameStable(require_change=False),
            )
        ),
        observation(workspace=1),
        {"fixture_state": "draft_saved"},
    )
    assert isinstance(result, Verified)
    assert result.predicates == (
        "window_class",
        "title_contains",
        "workspace",
    )


def test_deterministic_mismatch_is_not_overridden_by_frame_diff() -> None:
    result = Verifier().check(
        receipt(expects=(WindowClass("firefox"), FrameStable())),
        observation(active_class="fixture-gui", image=rgb_image(fill=(255, 255, 255))),
        {},
    )
    assert isinstance(result, Mismatch)
    assert "window_class" in result.reason


def test_fixture_state_requires_fresh_fixture_state() -> None:
    verifier = Verifier()
    expects = (FixtureState({"compose_open": True}),)
    assert isinstance(
        verifier.check(receipt(expects=expects), observation(), {"compose_open": True}),
        Verified,
    )
    assert isinstance(
        verifier.check(receipt(expects=expects), observation(), {"compose_open": False}),
        Mismatch,
    )
    assert isinstance(verifier.check(receipt(expects=expects), observation(), None), Unknown)

    string_expect = (FixtureState("sent"),)
    assert isinstance(
        verifier.check(
            receipt(expects=string_expect),
            observation(),
            {"fixture_state": "sent"},
        ),
        Verified,
    )


def test_missing_data_is_unknown_not_verified() -> None:
    # Missing active context cannot prove a window predicate.
    obs = observation()
    broken = replace(obs, context={})
    assert isinstance(
        Verifier().check(receipt(expects=(WindowClass("fixture-gui"),)), broken, {}),
        Unknown,
    )
    assert isinstance(
        Verifier().check(receipt(expects=()), obs, {}),
        Unknown,
    )


def test_frame_diff_fallback_verified_and_mismatch() -> None:
    before = rgb_image(fill=(0, 0, 0))
    changed = rgb_image(fill=(0, 0, 0), pixel=((1, 1), (255, 255, 255)))
    unchanged = rgb_image(fill=(0, 0, 0))
    verifier = Verifier()
    expects = (FrameStable(require_change=True, min_changed_fraction=0.01),)

    changed_result = verifier.check(
        receipt(expects=expects, before_image=before),
        observation(image=changed),
        {},
    )
    assert isinstance(changed_result, Verified)
    assert changed_result.predicates == ("frame_stable",)

    unchanged_result = verifier.check(
        receipt(expects=expects, before_image=before),
        observation(image=unchanged),
        {},
    )
    assert isinstance(unchanged_result, Mismatch)
    assert "frame" in unchanged_result.reason

    missing_result = verifier.check(
        receipt(expects=expects, before_image=None),
        observation(image=changed),
        {},
    )
    assert isinstance(missing_result, Unknown)


def test_approval_and_manual_rescue_are_recorded_separately_not_success() -> None:
    verifier = Verifier()
    approved = verifier.check(
        receipt(
            approval=True,
            manual_rescue=False,
            expects=(FixtureState({"sent": True}),),
        ),
        observation(),
        {"sent": True},
    )
    assert isinstance(approved, Verified)
    assert approved.approval is True
    assert approved.manual_rescue is False

    rescued = verifier.check(
        receipt(
            approval=True,
            manual_rescue=True,
            expects=(FixtureState({"sent": True}),),
        ),
        observation(),
        {"sent": True},
    )
    assert isinstance(rescued, Verified)
    assert rescued.manual_rescue is True
    # The verifier reports state; the loop decides autonomous success only when
    # manual rescue is absent and approvals remain separately accounted.


def test_wire_expectation_maps_to_deterministic_predicates() -> None:
    expects = expectations_from_wire(
        Expectation(
            active_window_class="fixture-gui",
            title_contains="Fixture",
            workspace=2,
            fixture_state="sent",
        )
    )
    assert expects == (
        WindowClass("fixture-gui"),
        TitleContains("Fixture"),
        Workspace(2),
        FixtureState("sent"),
    )
