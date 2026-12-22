"""Task 16 lock/session safety, crash recovery, and service hardening tests.

These tests verify the host-safe invariants without claiming to cover VM/root
or live-session VT-switch lanes that are documented in docs/security.md.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config"
SKYN_UNIT = CONFIG / "skynetd.service"
AGENT_UNIT = CONFIG / "skynet-agent-local.service"
LLAMA_UNIT = CONFIG / "llama-server.service"


def _parse_unit_directives(path: Path) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    lines: list[str] = []
    current = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current:
            current = current + " " + stripped
        else:
            current = stripped
        if current.endswith("\\"):
            current = current[:-1].rstrip()
            continue
        lines.append(current)
        current = ""
    if current:
        lines.append(current)
    for line in lines:
        if line.startswith("[") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        directives.setdefault(key.strip(), []).append(value.strip())
    return directives


def test_skynetd_service_enforces_least_privilege_without_network_egress() -> None:
    unit = _parse_unit_directives(SKYN_UNIT)
    assert unit.get("NoNewPrivileges") == ["yes"]
    assert unit.get("ProtectSystem") == ["strict"]
    assert unit.get("ProtectHome") == ["read-only"]
    assert unit.get("PrivateTmp") == ["yes"]
    assert unit.get("PrivateDevices") == ["yes"]
    assert unit.get("RestrictAddressFamilies") == ["AF_UNIX"]
    assert unit.get("RestrictNamespaces") == ["yes"]
    assert unit.get("LockPersonality") == ["yes"]
    assert unit.get("MemoryDenyWriteExecute") == ["yes"]
    assert unit.get("SystemCallFilter") == ["@system-service"]
    assert unit.get("CapabilityBoundingSet") == [""]
    assert unit.get("UMask") == ["0077"]
    assert unit.get("StateDirectory") == ["skynet/daemon-journal"]
    assert unit.get("StateDirectoryMode") == ["0700"]
    assert unit.get("RuntimeDirectory") == ["skynet"]
    assert unit.get("RuntimeDirectoryMode") == ["0700"]


def test_agent_and_model_units_isolate_network_namespace() -> None:
    for path in (AGENT_UNIT, LLAMA_UNIT):
        unit = _parse_unit_directives(path)
        assert unit.get("PrivateNetwork") == ["yes"], f"{path.name} missing PrivateNetwork=yes"
        assert unit.get("IPAddressDeny") == ["any"], f"{path.name} missing IPAddressDeny=any"
        assert unit.get("NoNewPrivileges") == ["yes"]
        assert unit.get("ProtectSystem") == ["strict"]
        assert unit.get("ProtectHome") == ["read-only"]
        assert unit.get("CapabilityBoundingSet") == [""]
        assert unit.get("UMask") == ["0077"]
    llama = _parse_unit_directives(LLAMA_UNIT)
    assert llama.get("RestrictAddressFamilies") == ["AF_UNIX"]
    assert "--host %t/skynet/llama.sock" in " ".join(llama.get("ExecStart", []))


def test_systemd_analyze_verify_reports_no_syntax_errors() -> None:
    if shutil.which("systemd-analyze") is None:
        return
    proc = subprocess.run(
        ["systemd-analyze", "verify", str(SKYN_UNIT), str(AGENT_UNIT), str(LLAMA_UNIT)],
        capture_output=True,
        text=True,
        check=False,
    )
    # Uninstalled ExecStart binaries are expected in a source checkout; reject
    # any real unit-syntax or unknown-directive diagnostics. systemd-analyze
    # may also warn about dependency units installed on the host (for example,
    # distribution units with deprecated options), so ignore diagnostics that
    # do not refer to the repository's units.
    noise = "is not executable: No such file or directory"
    units = (SKYN_UNIT, AGENT_UNIT, LLAMA_UNIT)
    prefixes = (*map(str, units), *(f"{path.name}:" for path in units))
    real_lines = [
        line.strip()
        for line in (proc.stdout + "\n" + proc.stderr).splitlines()
        if line.strip() and noise not in line and line.strip().startswith(prefixes)
    ]
    assert not real_lines, f"unexpected systemd-analyze errors: {real_lines}"


def _run_cargo_tests(target: str, expected: tuple[str, ...]) -> None:
    cmd = [
        "cargo",
        "test",
        "-p",
        "skynetd",
        "--test",
        target,
        "--locked",
        "--",
        "--exact",
        *expected,
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    output = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"cargo test {target} failed:\n{output}"
    for name in expected:
        assert f"test {name} ... ok" in proc.stdout, (
            f"expected passing test {name!r} in cargo test {target} output:\n{output}"
        )


def test_session_guard_and_lifecycle_crash_matrix_exist_and_pass() -> None:
    _run_cargo_tests(
        "session_guard",
        (
            "lock_latches_pause_until_explicit_user_resume",
            "suspend_vt_session_and_target_changes_fail_closed",
        ),
    )
    _run_cargo_tests(
        "lifecycle",
        (
            "lock_and_suspend_pause_and_require_explicit_resume",
            "agent_disconnect_mid_drag_cancels_execution_and_releases_connection",
            "service_executor_releases_owned_input_on_cancellation",
            "session_end_during_confirmed_execution_cancels_dispatch",
            "watchdog_timeout_pauses_cancels_input_and_explicit_resume_recovers",
            "forced_kill_replays_pre_dispatch_record_as_in_doubt_after_restart",
            "daemon_restart_restores_session_budget_and_requires_user_authorized_rebind",
        ),
    )


def test_model_server_down_blocks_visual_actions_but_allows_structured_route() -> None:
    import sys

    sys.path.insert(0, str(ROOT / "agent"))
    from skynet_agent.loop import VisualLoop
    from skynet_agent.models.base import ModelUnavailableError
    from skynet_agent.observe import ImageBuffer, make_observation_packet
    from skynet_agent.router import Router

    router = Router()
    target = {"kind": "window", "address": "0xabc", "observation_seq": 1}
    structured = router.route("open firefox", target=target)
    assert structured.kind == "structured"
    visual = router.route("Click the blue Compose button in the toolbar", target=target)
    assert visual.kind == "fallback_vision"

    img = ImageBuffer.from_rgb(bytes([10, 20, 30]) * (4 * 4), 4, 4)
    pkt = make_observation_packet(
        image=img,
        typed_target=target,
        context={
            "active": {"address": "0xabc", "class": "dev.skynet.fixture"},
            "observation": {"target": target, "seq": 1},
        },
        user_instruction="Click the blue Compose button in the toolbar",
    )

    class Obs:
        def capture(self, instruction: str, history: object) -> object:
            _ = instruction, history
            return pkt

        def fresh(self, previous: object) -> object:
            return previous

        def release(self, observation: object) -> None:
            _ = observation

    class DownModel:
        def propose(self, **kwargs: object) -> object:
            _ = kwargs
            raise ModelUnavailableError("llama-server socket unavailable")

    class StubDaemon:
        def get_context(self) -> dict[str, object]:
            return pkt.context

        def propose(self, action: dict[str, object]) -> dict[str, object]:
            raise AssertionError(f"must not execute when model server is down: {action}")

    loop = VisualLoop(observer=Obs(), model=DownModel(), daemon=StubDaemon(), max_retries=0)
    result = loop.run_instruction("Click the blue Compose button in the toolbar")
    assert result.ok is False
    assert result.ask_user is True
    assert result.executed_actions == 0
    assert result.error is not None and "unavailable" in result.error.lower()
