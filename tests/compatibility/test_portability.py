"""Host-safe compatibility fixture runner tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check-portability"
FIXTURES = ROOT / "tests" / "compatibility"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_self_test_passes_without_live_compositor() -> None:
    result = _run("--self-test")
    assert result.returncode == 0, result.stderr
    assert "check-portability self-test: PASS" in result.stdout
    assert "no live compositor/action touched" in result.stdout
    assert "no second backend or privileged helper is implemented" in result.stdout


def test_supported_profile_passes_and_marks_milestone_incomplete() -> None:
    result = _run(
        "--profile",
        str(FIXTURES / "hyprland-0.57.2-supported.json"),
        "--json",
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["supported"] is True
    assert payload["action_attempted"] is False
    assert payload["uinput_fallback"] == "disabled"
    assert payload["second_backend_implemented"] is False
    assert payload["helper_implemented"] is False
    assert payload["portability_milestone_complete"] is False
    assert payload["protocols_observed"]["hyprland_toplevel_export_manager_v1"] == 2
    assert payload["protocols_observed"]["zwlr_screencopy_manager_v1"] == 3


def test_unsupported_compositor_fails_before_action() -> None:
    result = _run("--profile", str(FIXTURES / "gnome-unsupported.json"), "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["reason"] == "unsupported_compositor"
    assert payload["supported"] is False
    assert payload["action_attempted"] is False
    assert payload["uinput_fallback"] == "disabled"


def test_missing_input_and_portal_capture_only_do_not_fall_back_to_uinput() -> None:
    for name in ("hyprland-missing-keyboard.json", "portal-capture-only.json"):
        result = _run("--profile", str(FIXTURES / name), "--json")
        assert result.returncode == 3
        payload = json.loads(result.stdout)
        assert payload["reason"] == "missing_native_input"
        assert payload["supported"] is False
        assert payload["action_attempted"] is False
        assert payload["uinput_fallback"] == "disabled"


def test_outdated_protocol_version_fails_before_action(tmp_path: Path) -> None:
    profile = json.loads((FIXTURES / "hyprland-0.57.2-supported.json").read_text(encoding="utf-8"))
    profile["name"] = "hyprland-outdated-virtual-pointer"
    profile["environment"]["wayland_protocols"]["zwlr_virtual_pointer_manager_v1"] = 1
    path = tmp_path / "outdated.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    result = _run("--profile", str(path), "--json")
    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["reason"] == "missing_native_input"
    assert payload["supported"] is False
    assert payload["action_attempted"] is False
    assert payload["outdated_protocols"] == {
        "zwlr_virtual_pointer_manager_v1": {"observed": 1, "minimum": 2}
    }


def test_helper_boundary_cases_are_denied_by_default() -> None:
    fixture = json.loads((FIXTURES / "helper-boundary-cases.json").read_text(encoding="utf-8"))
    assert fixture["cases"]
    names = {case["name"] for case in fixture["cases"]}
    assert "helper_impersonates_native_daemon" in names
    assert "helper_bypasses_authenticated_ipc" in names
    assert "helper_cross_uid_request_denied" in names
    assert "helper_cross_session_request_denied" in names
    assert "automatic_uinput_fallback_denied" in names
    assert "compliant_helper_metadata_still_not_implemented" in names
    for case in fixture["cases"]:
        assert case["expect"]["allowed"] is False
