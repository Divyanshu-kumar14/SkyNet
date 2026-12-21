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
