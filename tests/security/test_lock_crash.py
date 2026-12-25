"""Task 16 lock/session safety, crash recovery, and service hardening tests.

These tests verify the host-safe invariants without claiming to cover VM/root
or live-session VT-switch lanes that are documented in docs/security.md.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .rust import _run_cargo_tests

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
    assert unit.get("ReadWritePaths") == ["%S/skynet/daemon-journal", "-%h/Pictures/SkyNet"]
    assert unit.get("ExecStartPre") == ["+/usr/bin/mkdir -p -m 0700 %h/Pictures/SkyNet"]
    assert unit.get("ExecStart") == ["/usr/bin/skynetd"]
    assert unit.get("ConditionEnvironment") == [
        "XDG_SESSION_ID",
        "WAYLAND_DISPLAY",
        "HYPRLAND_INSTANCE_SIGNATURE",
    ]
    for key in ("PrivateNetwork", "RestrictRealtime", "RestrictSUIDSGID", "ProtectKernelTunables"):
        assert unit.get(key) == ["yes"], key
    assert unit.get("IPAddressDeny") == ["any"]
    assert unit.get("PrivateTmp") == ["yes"]
    assert "SKYNET_REQUIRE_PRIVATE_NETWORK=1" in unit["Environment"]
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
    assert "ExecStartPre" not in llama
    assert llama["ExecStart"][0].startswith(
        "%h/.local/bin/skynet-model-check --serve %h/.local/bin/llama-server "
    )
    assert "--host %t/skynet/llama.sock" in " ".join(llama.get("ExecStart", []))


def test_local_agent_masks_daemon_recovery_journal() -> None:
    daemon = _parse_unit_directives(SKYN_UNIT)
    agent = _parse_unit_directives(AGENT_UNIT)
    assert "%S/skynet/daemon-journal" in " ".join(daemon["ReadWritePaths"]).split()
    assert "-%S/skynet/daemon-journal" in " ".join(agent["InaccessiblePaths"]).split()


def test_local_units_disable_core_dumps() -> None:
    for path in (SKYN_UNIT, AGENT_UNIT, LLAMA_UNIT):
        unit = _parse_unit_directives(path)
        assert unit.get("LimitCORE") == ["0"], path.name


def test_systemd_analyze_verify_reports_no_syntax_errors() -> None:
    assert shutil.which("systemd-analyze") is not None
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
    assert proc.returncode == 0 or noise in proc.stderr, proc.stderr
    assert not real_lines, f"unexpected systemd-analyze errors: {real_lines}"


def test_session_guard_and_lifecycle_crash_matrix_exist_and_pass() -> None:
    _run_cargo_tests(
        "session_guard",
        (
            "lock_latches_pause_until_explicit_user_resume",
            "suspend_vt_session_and_target_changes_fail_closed",
            "logind_events_fail_closed_and_never_auto_resume",
            "target_identity_is_wired_into_server_session_guard",
        ),
    )
    _run_cargo_tests(
        "confirmation",
        (
            "raw_text_focus_change_and_desktop_pause_block_dispatch",
            "restricted_prompt_uses_one_child_per_approval_and_rechecks_focus",
            "confirmation_timeout_defaults_to_deny_and_target_change_invalidates_approval",
        ),
    )
    _run_cargo_tests(
        "lifecycle",
        (
            "independent_lock_sources_and_vt_invalidate_approval",
            "compositor_eof_is_not_an_idle_stream",
            "resume_cannot_clear_a_newer_pause",
            "model_death_during_confirmation_blocks_visual_release",
            "focus_change_without_a_new_frame_blocks_confirmed_pointer",
            "compositor_reconnect_and_monitor_loss_require_review",
        ),
    )
    _run_cargo_tests(
        "lifecycle",
        (
            "lock_and_suspend_pause_and_require_explicit_resume",
            "capture_pauses_when_idle_and_publishes_when_session_starts",
            "unauthorized_traffic_cannot_keep_an_idle_lease_alive",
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
    assert result.state == "paused"
    assert result.ask_user is True
    assert result.executed_actions == 0
    assert result.error is not None and "unavailable" in result.error.lower()

    from skynet_agent.action import ActionProposal

    class DiesAfterPlanning:
        checked = False

        def propose(self, **kwargs: object) -> ActionProposal:
            return ActionProposal.model_validate(
                {
                    "v": 1,
                    "id": "visual",
                    "target": target,
                    "action": "click",
                    "x": 0.5,
                    "y": 0.5,
                    "button": "left",
                    "count": 1,
                    "effect": "unknown",
                    "timeout_ms": 1500,
                }
            )

        async def health(self) -> None:
            self.checked = True
            raise ModelUnavailableError("server exited")

    model = DiesAfterPlanning()
    loop = VisualLoop(observer=Obs(), model=model, daemon=StubDaemon(), max_retries=0)
    result = loop.run_instruction("Click the blue Compose button in the toolbar")
    assert model.checked
    assert result.state == "paused" and result.executed_actions == 0
    assert result.error and "model_unavailable" in result.error

    from threading import Event
    from unittest.mock import Mock

    stop = Event()
    audit = Mock()
    audit.before_propose.side_effect = lambda **kwargs: stop.set()
    loop = VisualLoop(
        observer=Obs(),
        model=DownModel(),
        daemon=StubDaemon(),
        router=router,
        stop_event=stop,
        audit=audit,
    )
    result = loop.run_instruction("open firefox")
    audit.before_propose.assert_called_once()
    assert result.state == "paused" and result.executed_actions == 0
    assert audit.after_result.call_args.kwargs["error_code"] == "injection_suspended"

    class StructuredDaemon(StubDaemon):
        executed = False

        def propose(self, action: dict[str, object]) -> dict[str, object]:
            assert action["action"] == "adapter.launch"
            self.executed = True
            return {"ok": True, "result": {"decision": "allow", "executed": True}}

    daemon = StructuredDaemon()
    loop = VisualLoop(observer=Obs(), model=DownModel(), daemon=daemon, router=router, max_steps=1)
    result = loop.run_instruction("open firefox")
    assert daemon.executed and result.executed_actions == 1 and result.model_calls == 0


def test_doctor_requires_distinct_live_loopback_namespaces(tmp_path: Path) -> None:
    from unittest.mock import patch

    import pytest

    from skynet_agent.doctor import _check_services, _unit_network

    pid = tmp_path / "42"
    (pid / "net").mkdir(parents=True)
    (pid / "ns").mkdir()
    (pid / "ns/net").symlink_to("net:[42]")
    dev = pid / "net/dev"
    dev.write_text("header\ncolumns\n lo: 0\n")
    active = (0, "ActiveState=active\nMainPID=42\nPrivateNetwork=yes\n", "")
    with patch("skynet_agent.doctor._run_short", return_value=active):
        assert _unit_network("fixture", tmp_path) == "net:[42]"
        dev.write_text("header\ncolumns\n lo: 0\n eth0: 0\n")
        with pytest.raises(ValueError, match="loopback"):
            _unit_network("fixture", tmp_path)
    with (
        patch("skynet_agent.doctor._unit_network", return_value="net:[42]"),
        patch("skynet_agent.doctor._run_short", return_value=(1, "{}", "")),
        patch.dict("os.environ", XDG_RUNTIME_DIR=str(tmp_path)),
    ):
        report = _check_services()
    assert report["status"] == "fail"
    assert any("shares" in issue for issue in report["issues"])


def test_doctor_distinguishes_model_readiness_from_socket_presence() -> None:
    import os
    import socket
    import tempfile
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from unittest.mock import patch

    from skynet_agent.doctor import AGENT_SOCKET_FILE, DAEMON_SOCKET_FILE, _check_services

    def serve_health(listener: socket.socket, status: int) -> None:
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(3)
            assert conn.recv(4096).startswith(b"GET /health ")
            body = b'{"status":"ok"}'
            conn.sendall(
                f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
            )

    with ExitStack() as stack:
        root = stack.enter_context(tempfile.TemporaryDirectory())
        runtime = Path(root) / "skynet"
        runtime.mkdir(mode=0o700)
        stack.enter_context(patch.dict(os.environ, XDG_RUNTIME_DIR=root))
        stack.enter_context(patch("skynet_agent.doctor._unit_network", side_effect=lambda u: u))
        daemon = '{"ok":true,"desktop_actionable":true,"stopped":false,"paused":null}'
        stack.enter_context(patch("skynet_agent.doctor._run_short", return_value=(0, daemon, "")))
        for name in (AGENT_SOCKET_FILE, DAEMON_SOCKET_FILE, "llama.sock"):
            listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            listener.bind(str(runtime / name))
            (runtime / name).chmod(0o600)
            listener.settimeout(3)
            listener.listen()
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        for status, expected in ((503, "fail"), (200, "pass")):
            request = pool.submit(serve_health, listener, status)
            report = _check_services()
            request.result(timeout=4)
            assert report["status"] == expected, report
