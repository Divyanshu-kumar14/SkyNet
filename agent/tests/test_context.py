"""Task 13 tests for optional AT-SPI context enrichment and trust boundaries."""

from __future__ import annotations

from skynet_agent.context import (
    MAX_ATSPI_NODES,
    UiNode,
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
