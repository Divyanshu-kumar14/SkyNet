import pytest

from skynet_agent.action import Target
from skynet_agent.models.llama import ModelResponseError, VLMClient, _jedi_point
from skynet_agent.observe import ImageBuffer

TARGET = Target(kind="window", address="0x1", observation_seq=1)


def observation(x=0, width=800, scale=1.0, raw_width=800):
    return {
        "typed_target": TARGET.model_dump(),
        "image": ImageBuffer.from_rgb(bytes(raw_width * 600 * 3), raw_width, 600),
        "context": {
            "active": {"address": "0x1", "class": "fixture", "rect": [x, 0, width, 600]},
            "monitors": [
                {
                    "name": "DP-1",
                    "x": 0,
                    "y": 0,
                    "w": 1920,
                    "h": 1080,
                    "scale": scale,
                    "transform": 0,
                }
            ],
        },
    }


@pytest.mark.parametrize(
    "change", [{"x": 10}, {"width": 900}, {"scale": 1.25}, {"raw_width": 1000}]
)
def test_implicit_pointer_is_invalidated_when_geometry_changes(change):
    client = VLMClient("/tmp/unused.sock", prompt_convention="gui-owl-1.5")
    obs = observation()
    client._build_request(obs, "click", [], {"type": "object"})
    client.commit_jedi_state(target=TARGET, pointer=(0.4, 0.5))
    client._build_request(observation(), "scroll", [], {"type": "object"})
    assert client._remembered_jedi_pointer(TARGET) == (0.4, 0.5)
    client._build_request(observation(**change), "drag", [], {"type": "object"})
    assert client._remembered_jedi_pointer(TARGET) is None


def test_explicit_nonspatial_commit_does_not_commit_unexecuted_future_point():
    client = VLMClient("/tmp/unused.sock")
    client._pending_commit = {"target": TARGET, "pointer": (0.7, 0.8), "action_line": None}
    client.commit_jedi_state(target=TARGET, pointer=None)
    assert client._remembered_jedi_pointer(TARGET) is None
    client.commit_jedi_state(target=TARGET, pointer=(0.2, 0.3))
    client._pending_commit = {"target": TARGET, "pointer": (0.7, 0.8), "action_line": None}
    client.commit_jedi_state(target=TARGET, pointer=None)
    assert client._remembered_jedi_pointer(TARGET) == (0.2, 0.3)
    client.invalidate_jedi_pointer()
    assert client._remembered_jedi_pointer(TARGET) is None


@pytest.mark.parametrize("coord", [[10**400, 1], [float("inf"), 1], [True, 1], [-1, 1], [1001, 1]])
def test_coordinate_validation_rejects_invalid_without_numeric_overflow(coord):
    with pytest.raises(ModelResponseError):
        _jedi_point(coord, width=1000, height=1000)


def test_monitor_request_omits_window_local_accessibility_hints():
    client = VLMClient("/tmp/unused.sock", prompt_convention="gui-owl-1.5")
    obs = observation()
    obs["typed_target"] = {"kind": "monitor", "connector": "DP-1", "observation_seq": 1}
    obs["untrusted_screen"] = {
        "provenance": "untrusted_atspi",
        "window_size": [800, 600],
        "nodes": [
            {
                "role": "button",
                "name": "UNMATCHED_WINDOW_CONTROL",
                "state": ["visible", "showing"],
                "bounds": {"x": 10, "y": 10, "width": 100, "height": 20},
            }
        ],
    }
    result = client._build_request(obs, "click", [], {"type": "object"})
    assert "UNMATCHED_WINDOW_CONTROL" not in str(result.payload["messages"])


def test_projection_sweep_never_emits_invalid_coordinates():
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "bench-grounding-projection"
    run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert "synthetic_controls=9000" in run.stdout
    assert "current_invalid_coordinates=0" in run.stdout
