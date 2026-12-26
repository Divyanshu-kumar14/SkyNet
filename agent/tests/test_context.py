"""Task 13 tests for optional AT-SPI context enrichment and trust boundaries."""

from __future__ import annotations

import json

import pytest

from skynet_agent.context import (
    MAX_ATSPI_NODES,
    UiNode,
    actionable_state,
    control_center,
    effect_for_node,
    fallback_to_vision,
    for_audit,
    for_cloud,
    for_local_model,
    needs_handoff,
    sanitize_nodes,
)


def _raw_node(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "role": "push button",
        "name": "Compose",
        "state": ["visible", "showing"],
        "bounds": {"x": 12, "y": 40, "width": 100, "height": 32},
        "actions": ["click"],
        "sensitive": False,
        "trusted": True,
    }
    base.update(overrides)
    return base


def test_empty_electron_tree_falls_back_to_vision() -> None:
    assert fallback_to_vision(None) is True
    assert fallback_to_vision(()) is True
    assert fallback_to_vision(sanitize_nodes([])) is True
    nodes = sanitize_nodes([_raw_node()])
    assert fallback_to_vision(nodes) is False


def test_gtk_sensitive_state_is_actionability_and_not_privacy() -> None:
    flags = ["visible", "showing", "focusable", "sensitive"]
    nodes = sanitize_nodes(
        [
            _raw_node(state=flags),
            _raw_node(state=flags[:-1]),
            _raw_node(state=flags[1:]),
        ]
    )
    assert [actionable_state(node) for node in nodes] == [True, False, False]
    assert not nodes[0].sensitive


def test_dense_small_controls_require_an_unambiguous_visible_point() -> None:
    flags = ["visible", "showing", "enabled"]
    icon = _raw_node(name="Menu", state=flags, bounds={"x": 10, "y": 10, "width": 8, "height": 8})
    adjacent = _raw_node(
        name="Close", state=flags, bounds={"x": 18, "y": 10, "width": 8, "height": 8}
    )
    nodes = sanitize_nodes([icon, adjacent])
    assert control_center(nodes[0], nodes, (100, 100)) == (0.14, 0.14)
    nodes = sanitize_nodes([icon, {**adjacent, "bounds": icon["bounds"]}])
    assert control_center(nodes[0], nodes, (100, 100)) is None


def test_slider_readback_is_bounded_local_only() -> None:
    nodes = sanitize_nodes(
        [
            _raw_node(role="slider", slider_percent=42),
            _raw_node(role="slider", slider_percent=101),
            _raw_node(role="slider", slider_percent=True),
            _raw_node(role="slider", sensitive=True, slider_percent=42),
            _raw_node(role="entry", slider_percent=42),
        ]
    )
    assert [node.slider_percent for node in nodes] == [42, None, None, None, None]
    assert for_local_model(nodes, window_class="fixture")["nodes"][0]["slider_percent"] == 42
    assert "slider_percent" not in json.dumps(for_cloud(nodes, allow_atspi_cloud=True))
    assert "slider_percent" not in json.dumps(for_audit(nodes))


def test_password_role_triggers_handoff_and_strips_secret_text() -> None:
    nodes = sanitize_nodes(
        [
            _raw_node(
                role="password text",
                name="super-secret-password-value",
                state=["focused", "visible"],
                actions=["set_text", "click"],
            )
        ]
    )
    assert len(nodes) == 1
    assert isinstance(nodes[0], UiNode)
    assert nodes[0].sensitive is True
    assert nodes[0].name == ""
    assert nodes[0].actions == ()
    assert nodes[0].trusted is False
    handoff, reason = needs_handoff(nodes)
    assert handoff is True
    assert reason is not None and "password" in reason.lower()


def test_spoofed_labels_never_create_trusted_effects() -> None:
    nodes = sanitize_nodes(
        [
            _raw_node(name="Send", trusted=True),
            _raw_node(name="Delete", trusted=True),
            _raw_node(name="adapter.send", trusted=True),
        ]
    )
    for node in nodes:
        assert node.trusted is False
        assert effect_for_node(node) == "unknown"


def test_sensitive_text_stays_out_of_cloud_and_audit() -> None:
    nodes = sanitize_nodes(
        [
            _raw_node(role="password text", name="CANARY_PASSWORD_123"),
            _raw_node(role="entry", name="Subject: private payroll memo"),
            _raw_node(role="text box", name="Body: confidential draft text"),
            _raw_node(role="push button", name="Save Draft"),
        ]
    )
    # Never send AT-SPI text to cloud by default.
    assert for_cloud(nodes) == []
    # Even when explicitly opted in, sensitive and editable text stay out.
    cloud = for_cloud(nodes, allow_atspi_cloud=True)
    rendered_cloud = str(cloud)
    assert "CANARY_PASSWORD_123" not in rendered_cloud
    assert "private payroll memo" not in rendered_cloud
    assert "confidential draft text" not in rendered_cloud
    assert all(item["role"] != "password text" for item in cloud)

    audit = for_audit(nodes)
    rendered_audit = str(audit)
    assert "CANARY_PASSWORD_123" not in rendered_audit
    assert "private payroll memo" not in rendered_audit
    assert "confidential draft text" not in rendered_audit
    assert "Save Draft" in rendered_audit

    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    assert local["provenance"] == "untrusted_atspi"
    assert "CANARY_PASSWORD_123" not in str(local)


def test_sanitize_nodes_bounds_oversized_tree_and_drops_invalid_bounds() -> None:
    raw = [
        _raw_node(name=f"item-{i}", bounds={"x": 0, "y": i, "width": 0, "height": 10})
        for i in range(MAX_ATSPI_NODES + 40)
    ]
    nodes = sanitize_nodes(raw)
    assert len(nodes) == MAX_ATSPI_NODES
    assert all(node.bounds is None for node in nodes)


def test_daemon_observer_moves_sanitized_atspi_to_untrusted_screen() -> None:
    from skynet_agent.observe import DaemonObserver, ImageBuffer

    raw_bytes = bytes([10, 20, 30, 255]) * (4 * 4)
    img = ImageBuffer.from_bgra(raw_bytes, 4, 4)

    class FakeDaemon:
        def __init__(self, atspi: object) -> None:
            self._atspi = atspi

        def get_context(self) -> dict[str, object]:
            ctx: dict[str, object] = {
                "active": {"address": "0xabc", "class": "dev.skynet.fixture", "title": "Fixture"},
                "observation": {
                    "target": {"kind": "window", "address": "0xabc", "observation_seq": 3},
                    "seq": 3,
                },
            }
            if self._atspi is not None:
                ctx["atspi"] = self._atspi
            return ctx

        def get_frame(
            self,
            *,
            fresh_after_seq: int | None = None,
            max_width: int | None = None,
        ) -> dict[str, object]:
            _ = fresh_after_seq, max_width
            return {
                "seq": 3,
                "target": {"kind": "window", "address": "0xabc"},
                "width": 4,
                "height": 4,
                "stride": 16,
                "format": "BGRA",
                "image": img.data,
            }

    observer = DaemonObserver(
        FakeDaemon(
            {
                "provenance": "untrusted_atspi",
                "nodes": [_raw_node(name="Send", trusted=True)],
            }
        )
    )
    pkt = observer.capture("Click Compose", [])
    assert "atspi" not in pkt.context
    assert isinstance(pkt.untrusted_screen, dict)
    assert pkt.untrusted_screen["provenance"] == "untrusted_atspi"
    assert pkt.untrusted_screen["nodes"][0]["trusted"] is False

    empty_observer = DaemonObserver(FakeDaemon({"provenance": "untrusted_atspi", "nodes": []}))
    empty_pkt = empty_observer.capture("Click Compose", [])
    assert "atspi" not in empty_pkt.context
    assert empty_pkt.untrusted_screen is None


def test_visual_loop_hands_off_on_password_role_before_model_call() -> None:
    from skynet_agent.loop import VisualLoop
    from skynet_agent.observe import ImageBuffer, make_observation_packet

    img = ImageBuffer.from_rgb(bytes([10, 20, 30]) * (4 * 4), 4, 4)
    target = {"kind": "window", "address": "0xabc", "observation_seq": 1}
    pkt = make_observation_packet(
        image=img,
        typed_target=target,
        context={
            "active": {"address": "0xabc", "class": "dev.skynet.fixture"},
            "observation": {"target": target, "seq": 1},
        },
        user_instruction="Log in",
        untrusted_screen=for_local_model(
            sanitize_nodes([_raw_node(role="password text", name="SECRET_CANARY_999")]),
            window_class="dev.skynet.fixture",
        ),
    )

    class Obs:
        def capture(self, instruction: str, history: object) -> object:
            _ = instruction, history
            return pkt

        def fresh(self, previous: object) -> object:
            return previous

        def release(self, observation: object) -> None:
            _ = observation

    class BoomModel:
        def propose(self, **kwargs: object) -> object:
            raise AssertionError(f"model must not be called on password handoff: {kwargs}")

    class BoomDaemon:
        def get_context(self) -> dict[str, object]:
            return pkt.context

        def propose(self, action: dict[str, object]) -> dict[str, object]:
            raise AssertionError(f"daemon must not execute on password handoff: {action}")

    loop = VisualLoop(observer=Obs(), model=BoomModel(), daemon=BoomDaemon())
    result = loop.run_instruction("Log in")
    assert result.ok is False
    assert result.state == "paused"
    assert result.route_kind == "handoff"
    assert result.needs_user is True
    assert result.model_calls == 0
    assert result.executed_actions == 0
    assert "SECRET_CANARY_999" not in (result.error or "")


def test_project_atspi_for_model_scales_to_image_pixels_and_normalized() -> None:
    from skynet_agent.context import project_atspi_for_model

    nodes = sanitize_nodes(
        [
            _raw_node(role="application", name="fixture-gui", bounds=None),
            _raw_node(
                role="window",
                name="Fixture",
                bounds={"x": 0, "y": 0, "width": 879, "height": 677},
            ),
            _raw_node(
                role="text box",
                name="Body",
                state=["editable", "focusable", "showing", "visible"],
                bounds={"x": 130, "y": 208, "width": 737, "height": 34},
            ),
            _raw_node(role="scroll bar", name="", bounds=None),
            _raw_node(role="button", name="item-12", bounds=None),
        ]
    )
    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    assert local["window_size"] == [879, 677]

    jedi = project_atspi_for_model(local, target_width=1008, target_height=560)
    assert jedi["provenance"] == "untrusted_atspi"
    assert jedi["trusted"] is False
    assert jedi["coord_space"] == "image_px_1008x560"
    assert jedi["window_class"] == "dev.skynet.fixture"
    assert isinstance(jedi["nodes"], str)
    rows = [row.split("|") for row in jedi["nodes"].split(";") if row]
    assert all(row[0] not in {"application", "window", "scroll bar"} for row in rows)
    body = next(row for row in rows if len(row) > 1 and row[1] == "Body")
    px1 = round(130 / 879 * 1008)
    py1 = round(208 / 677 * 560)
    px2 = round((130 + 737) / 879 * 1008)
    py2 = round((208 + 34) / 677 * 560)
    assert body == [
        "txt",
        "Body",
        str(round((px1 + px2) / 2)),
        str(round((py1 + py2) / 2)),
        "e",
    ]
    # Bound-less non-sensitive nodes are omitted from the model projection.
    assert all(len(row) < 2 or row[1] != "item-12" for row in rows)
    encoded_jedi = json.dumps(jedi, ensure_ascii=False, separators=(",", ":"))
    assert encoded_jedi.count('"window_class"') == 1
    assert '"role"' not in encoded_jedi
    assert '"rect"' not in encoded_jedi
    assert '"state"' not in encoded_jedi

    qwen = project_atspi_for_model(local)
    assert qwen["coord_space"] == "normalized_0_1"
    qrows = [row.split("|") for row in qwen["nodes"].split(";") if row]
    qbody = next(row for row in qrows if len(row) > 1 and row[1] == "Body")
    x1 = 130 / 879
    x2 = (130 + 737) / 879
    y1 = 208 / 677
    y2 = (208 + 34) / 677
    assert qbody == [
        "txt",
        "Body",
        str(round((x1 + x2) / 2, 4)),
        str(round((y1 + y2) / 2, 4)),
        "e",
    ]


def test_project_atspi_for_model_drops_offscreen_but_keeps_redacted_sensitive() -> None:
    from skynet_agent.context import project_atspi_for_model

    nodes = sanitize_nodes(
        [
            _raw_node(
                role="window",
                name="Fixture",
                bounds={"x": 0, "y": 0, "width": 1000, "height": 600},
            ),
            _raw_node(
                role="push button",
                name="Compose",
                bounds={"x": 100, "y": 100, "width": 200, "height": 80},
            ),
            _raw_node(role="button", name="item-12", bounds=None),
            _raw_node(role="button", name="item-13", bounds=None, state=["showing"]),
            _raw_node(
                role="password text",
                name="CANARY_SECRET",
                bounds=None,
                sensitive=True,
            ),
        ]
    )
    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    # Handoff input (`for_local_model`) remains untouched and keeps all nodes.
    assert any(n["name"] == "item-12" for n in local["nodes"])
    assert any(n["role"] == "password text" for n in local["nodes"])

    jedi = project_atspi_for_model(local, target_width=1000, target_height=600)
    rows = [row.split("|") for row in jedi["nodes"].split(";") if row]
    names = [row[1] for row in rows]
    assert "item-12" not in names
    assert "item-13" not in names
    assert "CANARY_SECRET" not in str(jedi)
    sensitive = next(row for row in rows if row[0] == "pw")
    assert sensitive == ["pw", "", "?", "?", "p"]
    compose = next(row for row in rows if len(row) > 1 and row[1] == "Compose")
    assert compose == ["btn", "Compose", "200", "140"]


def test_project_atspi_for_model_prioritizes_interactive_and_caps_40() -> None:
    from skynet_agent.context import MAX_PROJECTED_ATSPI_NODES, project_atspi_for_model

    assert MAX_PROJECTED_ATSPI_NODES == 40
    raw = [
        _raw_node(
            role="window",
            name="Fixture",
            bounds={"x": 0, "y": 0, "width": 1000, "height": 600},
        )
    ]
    raw.extend(
        _raw_node(
            role="label",
            name=f"Label-{i}",
            bounds={"x": 0, "y": i, "width": 1000, "height": 10},
        )
        for i in range(60)
    )
    raw.extend(
        _raw_node(
            role="section",
            name="",
            bounds={"x": 0, "y": 0, "width": 1000, "height": 10},
        )
        for _ in range(5)
    )
    raw.extend(
        _raw_node(
            role="push button",
            name=f"Button-{i}",
            bounds={"x": 10, "y": 10, "width": 100, "height": 30},
        )
        for i in range(6)
    )
    projected = project_atspi_for_model(
        for_local_model(sanitize_nodes(raw), window_class="dev.skynet.fixture"),
        target_width=1000,
        target_height=600,
    )
    rows = [row.split("|") for row in projected["nodes"].split(";") if row]
    assert len(rows) == 40
    names = {row[1] for row in rows}
    assert {f"Button-{i}" for i in range(6)} <= names
    assert all(row[1] != "" for row in rows)
    # Document order is preserved among the selected nodes.
    order = [row[1] for row in rows]
    assert order[-6:] == [f"Button-{i}" for i in range(6)]


def _browser_like_screen() -> dict[str, object]:
    raw = [
        _raw_node(
            role="window",
            name="Fixture",
            bounds={"x": 0, "y": 0, "width": 760, "height": 600},
        ),
        _raw_node(
            role="label",
            name="SkyNet fixture: browser",
            bounds={"x": 12, "y": 12, "width": 300, "height": 24},
        ),
    ]
    for i, name in enumerate(("Compose", "Send", "Save Draft", "Discard")):
        raw.append(
            _raw_node(
                role="push button",
                name=name,
                bounds={"x": 12 + i * 110, "y": 44, "width": 100, "height": 32},
            )
        )
    for i, name in enumerate(("To", "Subject", "Body")):
        raw.append(
            _raw_node(
                role="text box",
                name=name,
                state=["editable", "showing", "visible"],
                bounds={"x": 12, "y": 88 + i * 44, "width": 736, "height": 36},
            )
        )
    raw.append(
        _raw_node(
            role="list item",
            name="Normal",
            bounds={"x": 12, "y": 220, "width": 120, "height": 30},
        )
    )
    raw.append(
        _raw_node(
            role="list item",
            name="High Priority",
            bounds={"x": 140, "y": 220, "width": 140, "height": 30},
        )
    )
    raw.append(
        _raw_node(
            role="slider",
            name="",
            bounds={"x": 12, "y": 258, "width": 300, "height": 24},
        )
    )
    raw.append(
        _raw_node(
            role="scroll pane",
            name="",
            bounds={"x": 12, "y": 292, "width": 736, "height": 290},
        )
    )
    for index in range(12):
        raw.append(
            _raw_node(
                role="list item",
                name=f"item-{index + 1}",
                bounds={"x": 20, "y": 300 + index * 22, "width": 700, "height": 20},
            )
        )
    return for_local_model(sanitize_nodes(raw), window_class="dev.skynet.fixture")


def test_project_atspi_for_model_compact_prompt_budget() -> None:
    from skynet_agent.context import project_atspi_for_model

    projected = project_atspi_for_model(
        _browser_like_screen(),
        target_width=1008,
        target_height=560,
    )
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded) < 600, f"projected screen is {len(encoded)} chars: {encoded}"


@pytest.mark.parametrize("scale", [1.25, 1.5])
def test_project_atspi_for_model_hidpi_scale_window_extents_to_screenshot(
    scale: float,
) -> None:
    from skynet_agent.context import project_atspi_for_model

    logical_w, logical_h = 800, 600
    pixel_w, pixel_h = round(logical_w * scale), round(logical_h * scale)
    nodes = sanitize_nodes(
        [
            _raw_node(
                role="window",
                name="Fixture",
                bounds={"x": 0, "y": 0, "width": logical_w, "height": logical_h},
            ),
            _raw_node(
                role="text box",
                name="Subject",
                state=["editable", "focused", "visible", "showing", "enabled"],
                bounds={"x": 160, "y": 120, "width": 320, "height": 120},
            ),
        ]
    )
    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    assert local["window_size"] == [logical_w, logical_h]

    pixel = project_atspi_for_model(
        local,
        target_width=pixel_w,
        target_height=pixel_h,
    )
    assert pixel["coord_space"] == f"image_px_{pixel_w}x{pixel_h}"
    prow = [row.split("|") for row in pixel["nodes"].split(";") if row]
    subject = next(row for row in prow if len(row) > 1 and row[1] == "Subject")
    assert subject[0:2] == ["txt", "Subject"]
    assert subject[2] == str(round(0.4 * pixel_w))
    assert subject[3] == str(round(0.3 * pixel_h))
    assert subject[4] == "fe"

    normalized = project_atspi_for_model(local)
    nrows = [row.split("|") for row in normalized["nodes"].split(";") if row]
    nsubject = next(row for row in nrows if len(row) > 1 and row[1] == "Subject")
    assert nsubject == ["txt", "Subject", "0.4", "0.3", "fe"]


def test_project_atspi_for_model_emits_slider_track_span() -> None:
    from skynet_agent.context import project_atspi_for_model

    nodes = sanitize_nodes(
        [
            _raw_node(
                role="window",
                name="Fixture",
                bounds={"x": 0, "y": 0, "width": 1000, "height": 500},
            ),
            _raw_node(
                role="slider",
                name="Slider:",
                bounds={"x": 40, "y": 230, "width": 952, "height": 20},
            ),
        ]
    )
    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    px = project_atspi_for_model(local, target_width=1000, target_height=1000)
    assert "sld|Slider:|516|480|x=40-992" in px["nodes"]
    norm = project_atspi_for_model(local)
    assert "sld|Slider:|0.516|0.48|x=0.04-0.992" in norm["nodes"]


def test_project_atspi_for_model_emits_filled_only_for_non_sensitive_local_nodes() -> None:
    from skynet_agent.context import project_atspi_for_model

    nodes = sanitize_nodes(
        [
            _raw_node(
                role="window",
                name="Fixture",
                bounds={"x": 0, "y": 0, "width": 800, "height": 600},
            ),
            _raw_node(
                role="text box",
                name="Subject",
                state=["editable", "focused", "visible", "showing", "enabled"],
                bounds={"x": 100, "y": 100, "width": 300, "height": 40},
                filled=True,
            ),
            _raw_node(
                role="text box",
                name="Body",
                state=["editable", "visible", "showing", "enabled"],
                bounds={"x": 100, "y": 160, "width": 300, "height": 80},
                filled=False,
            ),
            _raw_node(
                role="password text",
                name="SECRET_PW_CANARY",
                state=["editable", "focused", "visible", "showing", "enabled"],
                bounds={"x": 100, "y": 260, "width": 300, "height": 40},
                filled=True,
            ),
            _raw_node(
                role="text box",
                name="InvalidFilled",
                state=["editable", "visible", "showing", "enabled"],
                bounds={"x": 100, "y": 320, "width": 300, "height": 40},
                filled="not-a-bool",
            ),
        ]
    )
    assert nodes[1].filled is True
    assert nodes[2].filled is False
    assert nodes[3].filled is None
    assert nodes[4].filled is None

    # Audit and cloud views must never expose filled state (or raw text).
    assert for_cloud(nodes) == []
    for item in for_cloud(nodes, allow_atspi_cloud=True):
        assert "filled" not in item
        assert "SECRET_PW_CANARY" not in str(item)
    for item in for_audit(nodes):
        assert "filled" not in item
        assert "SECRET_PW_CANARY" not in str(item)

    local = for_local_model(nodes, window_class="dev.skynet.fixture")
    by_name = {n["name"]: n for n in local["nodes"]}
    assert by_name["Subject"]["filled"] is True
    assert by_name["Body"]["filled"] is False
    assert "filled" not in by_name["InvalidFilled"]
    assert all("filled" not in n for n in local["nodes"] if n["role"] == "password text")

    projected = project_atspi_for_model(local, target_width=800, target_height=600)
    rows = [row.split("|") for row in projected["nodes"].split(";") if row]
    subj = next(row for row in rows if len(row) > 1 and row[1] == "Subject")
    body = next(row for row in rows if len(row) > 1 and row[1] == "Body")
    pw = next(row for row in rows if row[0] == "pw")
    assert subj[4] == "fe,filled=1"
    assert body[4] == "e,filled=0"
    assert pw == ["pw", "", "250", "280", "fep"]


def test_daemon_observer_skips_atspi_for_monitor_targets() -> None:
    from skynet_agent.observe import DaemonObserver, ImageBuffer

    img = ImageBuffer.from_bgra(bytes([0, 0, 0, 255]) * 16, 4, 4)

    class MonitorDaemon:
        def get_context(self) -> dict[str, object]:
            return {
                "monitors": [{"name": "HEADLESS-1"}],
                "observation": {
                    "target": {"kind": "monitor", "connector": "HEADLESS-1", "observation_seq": 1},
                    "seq": 1,
                },
                "atspi": {"provenance": "untrusted_atspi", "nodes": [_raw_node(name="Send")]},
            }

        def get_frame(
            self,
            *,
            fresh_after_seq: int | None = None,
            max_width: int | None = None,
        ) -> dict[str, object]:
            _ = fresh_after_seq, max_width
            return {
                "seq": 1,
                "target": {"kind": "monitor", "connector": "HEADLESS-1"},
                "width": 4,
                "height": 4,
                "stride": 16,
                "format": "BGRA",
                "image": img.data,
            }

    pkt = DaemonObserver(MonitorDaemon()).capture("Click", [])
    assert "atspi" not in pkt.context
    assert pkt.untrusted_screen is None


@pytest.mark.parametrize("grid", [None, (1000, 1000), (560, 336)])
def test_projection_clips_only_visible_intersection_and_never_invents_edge(grid):
    from skynet_agent.context import project_atspi_for_model

    raw = [
        _raw_node(name="Partial", bounds=dict(x=-25, y=10, width=50, height=50)),
        _raw_node(name="Outside right", bounds=dict(x=1000, y=10, width=50, height=50)),
        _raw_node(name="Outside left", bounds=dict(x=-50, y=10, width=50, height=50)),
        _raw_node(name="Hidden", state=["visible"], bounds=dict(x=15, y=15, width=50, height=50)),
        _raw_node(name="Bottom", bounds=dict(x=15, y=600, width=50, height=50)),
        _raw_node(
            role="slider", name="Clipped slider", bounds=dict(x=-20, y=50, width=400, height=20)
        ),
    ]
    screen = dict(provenance="untrusted_atspi", window_size=[1000, 600], nodes=raw)
    kwargs = {} if grid is None else dict(target_width=grid[0], target_height=grid[1])
    rows = {
        r[1]: r
        for r in map(
            lambda x: x.split("|"), project_atspi_for_model(screen, **kwargs)["nodes"].split(";")
        )
    }
    for name in ("Outside right", "Outside left", "Hidden", "Bottom"):
        assert rows[name][2:4] == ["?", "?"]
    x = float(rows["Partial"][2]) / (grid[0] if grid else 1) * 1000
    y = float(rows["Partial"][3]) / (grid[1] if grid else 1) * 600
    assert 0 < x < 25 and 10 < y < 60
    assert "x=" not in "|".join(rows["Clipped slider"])


def test_projection_prioritizes_named_visible_control_and_rejects_unrepresentable_center():
    from skynet_agent.context import project_atspi_for_model

    raw = [_raw_node(name=f"Control {i}") for i in range(60)]
    raw += [
        _raw_node(name="Save document"),
        _raw_node(name="Tiny", bounds=dict(x=999, y=599, width=1, height=1)),
    ]
    screen = dict(provenance="untrusted_atspi", window_size=[1000, 600], nodes=raw)
    result = project_atspi_for_model(
        screen, instruction='Click the "Save document" button', target_width=560, target_height=336
    )
    assert len(result["nodes"].split(";")) == 40
    assert "Save document|" in result["nodes"]
    tiny = project_atspi_for_model(
        dict(screen, nodes=raw[-1:]), target_width=560, target_height=336
    )
    assert tiny["nodes"] == "btn|Tiny|?|?"


def test_projection_handles_unique_frame_and_ambiguous_root():
    from skynet_agent.context import project_atspi_for_model

    root = _raw_node(role="frame", name="Fixture", bounds=dict(x=0, y=0, width=1000, height=600))
    button = _raw_node(name="Save")
    screen = for_local_model(sanitize_nodes([root, button]), window_class="app")
    assert screen["window_size"] == [1000, 600]
    assert (
        "Save|?"
        not in project_atspi_for_model(screen, target_width=1000, target_height=600)["nodes"]
    )
    ambiguous = for_local_model(sanitize_nodes([root, root, button]), window_class="app")
    assert (
        "Save|?|?"
        in project_atspi_for_model(ambiguous, target_width=1000, target_height=600)["nodes"]
    )
