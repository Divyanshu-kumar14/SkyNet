"""Task 9 unit tests for AgentSession state machine, revalidation, stop, and CLI."""

from __future__ import annotations

import fcntl
import json
import os
import socket
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.action import ActionProposal
from skynet_agent.audit import AgentAudit
from skynet_agent.cli import main as cli_main
from skynet_agent.router import Router
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.session import AgentSession
from skynet_agent.transport import JsonlConnection
from skynet_agent.verify import expects_from_payload


class FakeDaemonTransport:
    """In-memory daemon IPC peer simulating context.get, action.propose, and stop."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.active_class = "alacritty"
        self.workspace = 1
        self.seq = 10
        self.stopped = False
        self.fail_on_propose: str | None = None
        self.on_propose_hook: Any = None

    def get_context(self) -> dict[str, Any]:
        return {
            "active": {
                "address": "0xabc",
                "class": self.active_class,
                "title": "Workspace window",
                "workspace": self.workspace,
            },
            "monitors": [{"name": "HEADLESS-1", "focused": True}],
            "clients": [
                {
                    "address": "0xabc",
                    "pid": 101,
                    "class": self.active_class,
                    "title": "Workspace window",
                    "workspace": self.workspace,
                }
            ],
            "observation": {
                "target": {"kind": "window", "address": "0xabc", "observation_seq": self.seq},
                "seq": self.seq,
            },
            "source": "daemon",
        }

    def propose(self, action: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(("action.propose", action))
        if self.on_propose_hook is not None:
            self.on_propose_hook(action)
        if self.stopped:
            return {"ok": False, "error": {"code": "injection_suspended", "message": "stopped"}}
        if self.fail_on_propose is not None:
            return {"ok": False, "error": {"code": self.fail_on_propose, "message": "failed"}}
        if action.get("action") == "adapter.launch":
            params = action["parameters"]
            self.active_class = str(params["command"])
            self.workspace = int(params.get("workspace") or self.workspace)
        elif action.get("action") == "adapter.workspace":
            self.workspace = int(action["parameters"]["workspace"])
        elif action.get("action") == "adapter.focus":
            if "class" in action["parameters"]:
                self.active_class = str(action["parameters"]["class"])
        return {
            "ok": True,
            "result": {
                "decision": "allow",
                "reason": "routine_adapter_verified",
                "action_id": action["id"],
                "executed": True,
                "event_count": 1,
                "duration_ms": 4,
                "detail": {"pid": 101},
            },
        }


def make_audit(tmp_path: Path) -> AgentAudit:
    audit_path = tmp_path / "state" / "audit.jsonl"
    journal_dir = tmp_path / "state" / "daemon-journal"
    journal_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return AgentAudit(path=audit_path, journal_dir=journal_dir)


@pytest.mark.parametrize("expected_title", ["Workspace window", "Unavailable title"])
def test_supervised_checkpoint_gates_dependency(tmp_path: Path, expected_title: str) -> None:
    daemon = FakeDaemonTransport()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "unused.sock",
        daemon_factory=lambda: (daemon, "fixture"),
        audit=make_audit(tmp_path),
    )
    service.supervisor.start()
    try:
        answer = service.dispatch(
            "phase3",
            "agent.do",
            {
                "instruction": "Switch workspaces and return",
                "steps": [
                    {
                        "instruction": "Switch to workspace 2",
                        "expect": {"title_contains": expected_title},
                    },
                    {"instruction": "Switch to workspace 1", "expect": {"workspace": 1}},
                ],
            },
        )["result"]
        success = expected_title == "Workspace window"
        assert answer["ok"] is success
        assert answer["model_calls"] == 0
        assert answer["executed_actions"] == 1 + success
        assert daemon.workspace == (1 if success else 2)
        progress = answer["details"]["plan"]
        assert progress["verified_steps"] == (2 if success else 0)
        assert progress["remaining_steps"] == (0 if success else 2)
    finally:
        service.supervisor.shutdown()


@pytest.mark.parametrize("expected_title", ["Workspace window", "Unavailable title"])
def test_supervised_plan_verifies_objective_after_last_checkpoint(
    tmp_path: Path, expected_title: str
) -> None:
    daemon = FakeDaemonTransport()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "unused.sock",
        daemon_factory=lambda: (daemon, "fixture"),
        audit=make_audit(tmp_path),
    )
    service.supervisor.start()
    try:
        payload = {
            "instruction": "Switch workspaces and return to the requested window",
            "steps": [
                {"instruction": "Switch to workspace 2", "expect": {"workspace": 2}},
                {"instruction": "Switch to workspace 1", "expect": {"workspace": 1}},
            ],
            "expect": {"title_contains": expected_title},
        }
        answer = service.dispatch("goal", "agent.do", payload)["result"]
        success = expected_title == "Workspace window"
        assert answer["ok"] is success
        assert answer["executed_actions"] == 2
        assert daemon.workspace == 1
        assert answer["details"]["plan"]["verified_steps"] == 1 + success
        assert answer["details"]["plan"]["remaining_steps"] == 1 - success
        if not success:
            assert answer["details"]["ask_user"]
        # A conflicting final workspace is rejected before any additional dispatch.
        payload["expect"] = {"workspace": 3}
        rejected = service.dispatch("conflict", "agent.do", payload)
        assert not rejected["ok"]
        assert "conflicts" in rejected["error"]["message"]
        assert len(daemon.requests) == 2
    finally:
        service.supervisor.shutdown()


def test_expanded_plan_keeps_original_action_budget(tmp_path: Path) -> None:
    daemon = FakeDaemonTransport()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "unused.sock",
        daemon_factory=lambda: (daemon, "fixture"),
        audit=make_audit(tmp_path),
    )
    entered = threading.Event()
    release = threading.Event()

    def hold_first(action):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)

    def checkpoint(workspace):
        return {
            "instruction": f"switch to workspace {workspace}",
            "expect": {"workspace": workspace},
        }

    daemon.on_propose_hook = hold_first
    service.supervisor.start()
    try:
        submitted = service.dispatch(
            "submit",
            "agent.submit",
            {
                "instruction": "Switch workspaces",
                "steps": [checkpoint(2), checkpoint(3)],
                "max_steps": 2,
            },
        )
        task_id = submitted["result"]["task_id"]
        assert entered.wait(2)
        assert service.dispatch("pause", "agent.pause_task", {"task_id": task_id})["ok"]
        release.set()
        deadline = time.monotonic() + 2
        while service.supervisor.registry.get(task_id)["state"] != "paused":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert service.dispatch(
            "append",
            "agent.modify",
            {"task_id": task_id, "operation": "append_steps", "value": [checkpoint(4)]},
        )["ok"]
        assert service.dispatch("resume", "agent.resume_task", {"task_id": task_id})["ok"]
        deadline = time.monotonic() + 2
        while True:
            status = service.supervisor.registry.get(task_id)
            if status["state"] == "failed":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert status["error_code"] == "plan_budget_exhausted"
        snapshot = service.supervisor.inspect_plan(task_id)
        assert len(snapshot["completed_steps"]) == 2
        assert len(snapshot["remaining_steps"]) == 1
        assert daemon.workspace == 3 and len(daemon.requests) == 2
    finally:
        release.set()
        service.supervisor.shutdown()


def test_session_runs_structured_firefox_workspace_with_zero_model_calls(tmp_path: Path) -> None:
    daemon = FakeDaemonTransport()
    transitions: list[str] = []
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(tmp_path),
        on_state_change=transitions.append,
    )
    result = session.run_instruction("open firefox on workspace 2")
    assert result.ok is True
    assert result.model_calls == 0
    assert result.executed_actions == 1
    assert result.route_kind == "structured"
    assert transitions[:3] == ["observing", "proposing", "acting"]
    assert [span.name for span in session.metrics.spans] == [
        "capture",
        "route",
        "structured",
        "verify",
        "interaction",
    ]
    span = session.metrics.spans[2]
    assert result.details["model_invocations"] == 0
    assert result.details["stage_latency_ms"]["route"]["n"] == 1
    op, action = daemon.requests[0]
    assert op == "action.propose"
    assert span.action_id == action["id"]
    assert span.frame_id == str(action["target"]["observation_seq"])
    assert "verifying" in transitions
    assert result.state == "idle"
    assert len(daemon.requests) == 1


def test_session_preempts_on_stop_and_blocks_subsequent_side_effect(tmp_path: Path) -> None:
    daemon = FakeDaemonTransport()
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(tmp_path),
    )

    def stop_during_propose(_action: dict[str, Any]) -> None:
        session.request_stop("cli")
        daemon.stopped = True

    daemon.on_propose_hook = stop_during_propose
    result = session.run_instruction("open firefox on workspace 2")
    assert result.ok is False
    assert result.state in {"paused", "stopped"}

    # Subsequent instruction must refuse while stopped/paused without proposing.
    assert [span.name for span in session.metrics.spans] == [
        "capture",
        "route",
        "preempt",
        "structured",
        "interaction",
    ]
    before = len(daemon.requests)
    blocked = session.run_instruction("focus firefox")
    assert blocked.ok is False
    assert len(daemon.requests) == before


class MonitorDaemon(FakeDaemonTransport):
    connector = "HEADLESS-1"

    def get_context(self) -> dict[str, Any]:
        context = super().get_context()
        context["observation"]["target"] = {"kind": "monitor", "connector": self.connector}
        return context


@pytest.mark.parametrize(
    "instruction",
    ["take a screenshot", "open firefox on workspace 2", "focus firefox", "switch to workspace 3"],
)
def test_monitor_actions_tolerate_animation(tmp_path: Path, instruction: str) -> None:
    daemon = MonitorDaemon()
    session = AgentSession(daemon=daemon, router=Router(), audit=make_audit(tmp_path))

    def advance() -> dict[str, Any]:
        daemon.seq += 1
        return daemon.get_context()

    session.set_pre_dispatch_context_probe(advance)
    result = session.run_instruction(instruction)
    assert result.ok, result.error
    assert len(daemon.requests) == 1


@pytest.mark.parametrize("connector", [None, "HEADLESS-2", "HEADLESS-1"])
def test_screenshot_requires_same_monitor_and_non_regressing_seq(
    tmp_path: Path, connector: str | None
) -> None:
    daemon = MonitorDaemon()
    session = AgentSession(daemon=daemon, router=Router(), audit=make_audit(tmp_path))

    def change() -> dict[str, Any]:
        if connector is None:
            return {}
        daemon.seq += -1 if connector == daemon.connector else 1
        daemon.connector = connector
        return daemon.get_context()

    session.set_pre_dispatch_context_probe(change)
    result = session.run_instruction("take a screenshot")
    assert "stale_target" in (result.error or "")
    assert not daemon.requests


@pytest.mark.parametrize("argv", [["-g", "HEADLESS-1", "x.png"], ["-o", "HEADLESS-1"]])
def test_other_grim_arguments_require_exact_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    daemon = MonitorDaemon()
    router = Router()
    context = daemon.get_context()
    target = dict(context["observation"]["target"], observation_seq=daemon.seq)
    decision = router.route("take a screenshot", target=target, context=context)
    assert decision.proposal is not None
    decision.proposal.argv = argv
    monkeypatch.setattr(router, "route", lambda *args, **kwargs: decision)
    session = AgentSession(daemon=daemon, router=router, audit=make_audit(tmp_path))

    def advance() -> dict[str, Any]:
        daemon.seq += 1
        return daemon.get_context()

    session.set_pre_dispatch_context_probe(advance)
    result = session.run_instruction("take a screenshot")
    assert "stale_target" in (result.error or "")
    assert not daemon.requests


def test_session_revalidates_target_freshness_before_side_effect(tmp_path: Path) -> None:
    daemon = FakeDaemonTransport()
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(tmp_path),
    )
    stale_hook_called = False

    def change_observation_before_dispatch() -> dict[str, Any]:
        nonlocal stale_hook_called
        if not stale_hook_called:
            stale_hook_called = True
            daemon.seq += 1
        return daemon.get_context()

    session.set_pre_dispatch_context_probe(change_observation_before_dispatch)
    result = session.run_instruction("focus firefox")
    assert result.ok is False
    assert "stale" in (result.error or "").lower()
    assert daemon.requests == []


def test_cli_do_and_stop_are_thin_ipc_clients_of_agent_service(tmp_path: Path) -> None:
    agent_sock = tmp_path / "agent.sock"
    received: list[dict[str, Any]] = []
    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server_sock.bind(str(agent_sock))
    os.chmod(agent_sock, 0o600)
    server_sock.listen(4)

    def serve_two() -> None:
        for _ in range(2):
            conn, _ = server_sock.accept()
            with conn:
                transport = JsonlConnection(conn)
                frame = transport.recv_frame()
                received.append(frame.value)
                op = frame.value["op"]
                if op == "agent.do":
                    transport.send_frame(
                        {
                            "id": frame.value["id"],
                            "ok": True,
                            "result": {
                                "ok": True,
                                "state": "idle",
                                "model_calls": 0,
                                "executed_actions": 1,
                                "route_kind": "structured",
                                "latency_ms": 5.0,
                            },
                        }
                    )
                else:
                    transport.send_frame(
                        {
                            "id": frame.value["id"],
                            "ok": True,
                            "result": {"stopped": True},
                        }
                    )

    thread = threading.Thread(target=serve_two, daemon=True)
    thread.start()
    try:
        rc_do = cli_main(
            ["do", "open firefox on workspace 2", "--agent-socket", str(agent_sock), "--json"]
        )
        rc_stop = cli_main(["stop", "--agent-socket", str(agent_sock), "--json"])
        thread.join(timeout=3.0)
    finally:
        server_sock.close()

    assert rc_do == 0
    assert rc_stop == 0
    assert [msg["op"] for msg in received] == ["agent.do", "agent.stop"]
    assert received[0]["payload"]["instruction"] == "open firefox on workspace 2"


@pytest.mark.parametrize("end", ["stop", "session.end", "disconnect", "focus_changed"])
def test_idle_session_watchdog(tmp_path: Path, end: str) -> None:
    from skynet_agent.session import SocketDaemonPeer

    daemon = FakeDaemonTransport()
    path = tmp_path / "daemon.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    peer = SocketDaemonPeer(path, timeout=3)
    beats: list[float] = []
    first = threading.Event()
    terminate = threading.Event()
    terminal = threading.Event()
    release = threading.Event()

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            wire = JsonlConnection(conn)
            last = time.monotonic()
            while True:
                try:
                    with wire.recv_frame() as frame:
                        req = frame.value
                except EOFError:
                    return
                now = time.monotonic()
                op = req["op"]
                if op != "session.end":
                    assert now - last < 2, "watchdog_heartbeat_timeout"
                last = now
                result: dict[str, Any]
                if op == "session.start":
                    result = {"session_handle": {"id": "sess-idle"}}
                elif op == "context.get":
                    result = daemon.get_context()
                elif op == "action.propose":
                    result = daemon.propose(req["payload"]["action"])["result"]
                elif op == "session.status":
                    assert req["session_handle"] == "sess-idle"
                    beats.append(now)
                    first.set()
                    result = {"active": True, "paused": None}
                    if terminate.is_set():
                        terminal.set()
                        if end == "disconnect":
                            return
                        if end == "stop":
                            assert release.wait(1), "stop blocked behind heartbeat I/O"
                        else:
                            result["paused"] = end
                else:
                    assert op == "session.end"
                    terminal.set()
                    wire.send_frame({"id": req["id"], "ok": True, "result": {}})
                    return
                wire.send_frame({"id": req["id"], "ok": True, "result": result})

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_factory=lambda: (
            (daemon, "sess-new") if terminate.is_set() else (peer, peer.connect_and_start())
        ),
        audit=make_audit(tmp_path),
    )
    service.start()
    try:
        args = ["--agent-socket", str(service.agent_socket), "--json"]
        assert cli_main(["do", "open firefox on workspace 2", *args]) == 0
        if end == "stop":
            time.sleep(2.2)  # Exceed the real daemon watchdog between CLI calls.
            assert len(beats) >= 2
            assert cli_main(["do", "open firefox on workspace 3", *args]) == 0
            assert service.dispatch("s", "agent.status", {})["result"]["healthy"]
        assert first.wait(1.8)
        if end == "disconnect":
            assert cli_main(["resume", *args]) == 0
            assert service.dispatch("s", "agent.status", {})["result"]["session_id"] == "sess-idle"
        if end == "session.end":
            service.stop_serving()
        else:
            terminate.set()
        assert terminal.wait(1.8)
        if end == "stop":
            assert send_agent_request(service.agent_socket, "agent.stop", timeout=1)["ok"]
            release.set()
        count = len(beats)
        time.sleep(1)
        assert len(beats) == count
        assert not service.dispatch("s", "agent.status", {})["result"]["healthy"]
        if end == "disconnect":
            # skynetd end-session revokes the socket. Only explicit resume can
            # release the latch, and the next instruction needs a fresh session.
            assert service.dispatch("s", "agent.status", {})["result"]["stopped"]
            assert cli_main(["resume", *args]) == 0
            assert service.dispatch("s", "agent.status", {})["result"]["session_id"] is None
            assert cli_main(["do", "open firefox on workspace 3", *args]) == 0
            assert service.dispatch("s", "agent.status", {})["result"]["session_id"] == "sess-new"
    finally:
        service.stop_serving()
        listener.close()
        worker.join(2)
    assert not worker.is_alive()


def test_agent_service_serves_do_and_preempts_concurrent_stop(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    agent_sock = runtime_dir / "agent.sock"
    control_sock = runtime_dir / "control.sock"
    stop_sock = runtime_dir / "skynet-stop.sock"
    ready_file = runtime_dir / "agent.ready"

    control_msgs: list[str] = []
    stop_msgs: list[str] = []

    def serve_fake_stop(sock_path: Path, sink: list[str]) -> socket.socket:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        srv.listen(4)

        def accept_once() -> None:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(4096).decode("utf-8", errors="replace")
                sink.append(data.strip())
                conn.sendall(b'{"ok":true,"command":"stop"}\n')

        threading.Thread(target=accept_once, daemon=True).start()
        return srv

    ctrl_srv = serve_fake_stop(control_sock, control_msgs)
    stop_srv = serve_fake_stop(stop_sock, stop_msgs)

    daemon = FakeDaemonTransport()
    audit = make_audit(tmp_path)
    service = AgentService(
        agent_socket=agent_sock,
        control_socket=control_sock,
        stop_socket=stop_sock,
        daemon_factory=lambda: (daemon, "sess-test-1"),
        audit=audit,
        ready_file=ready_file,
    )
    service.start()
    try:
        assert ready_file.exists()
        assert stat.S_IMODE(runtime_dir.lstat().st_mode) == 0o700
        assert stat.S_IMODE(agent_sock.lstat().st_mode) == 0o600

        assert (
            cli_main(
                ["do", "open firefox on workspace 2", "--agent-socket", str(agent_sock), "--json"]
            )
            == 0
        )
        assert cli_main(["status", "--agent-socket", str(agent_sock), "--json"]) == 0
        assert len(daemon.requests) == 1

        entered_propose = threading.Event()
        release_propose = threading.Event()

        def block_in_propose(_action: dict[str, Any]) -> None:
            entered_propose.set()
            release_propose.wait(timeout=3.0)
            daemon.stopped = True

        daemon.on_propose_hook = block_in_propose
        do_rc: list[int] = []

        def run_blocked_do() -> None:
            do_rc.append(
                cli_main(["do", "focus firefox", "--agent-socket", str(agent_sock), "--json"])
            )

        worker = threading.Thread(target=run_blocked_do, daemon=True)
        worker.start()
        assert entered_propose.wait(timeout=3.0)

        assert cli_main(["stop", "--agent-socket", str(agent_sock), "--json"]) == 0
        release_propose.set()
        worker.join(timeout=3.0)

        assert do_rc == [1]
        assert control_msgs == ["stop"]
        assert len(stop_msgs) == 1
        assert json.loads(stop_msgs[0])["command"] == "stop"

        before = len(daemon.requests)
        assert cli_main(["do", "focus firefox", "--agent-socket", str(agent_sock), "--json"]) == 1
        assert len(daemon.requests) == before
    finally:
        service.stop_serving()
        ctrl_srv.close()
        stop_srv.close()


def test_visual_session_honors_instruction_step_budget() -> None:
    class Observer:
        def capture(self, instruction: str, history: Any) -> Any:
            from skynet_agent.observe import make_observation_packet

            return make_observation_packet(
                image=b"not-used",
                typed_target={"kind": "window", "address": "0xabc", "observation_seq": 1},
                context={
                    "observation": {
                        "target": {
                            "kind": "window",
                            "address": "0xabc",
                            "observation_seq": 1,
                        },
                        "seq": 1,
                    }
                },
                user_instruction=instruction,
            )

        def fresh(self, previous: Any) -> Any:
            return previous

        def release(self, observation: Any) -> None:
            pass

    class Model:
        calls = 0

        async def propose(self, **kwargs: Any) -> Any:
            self.calls += 1
            return ActionProposal.model_validate(
                {
                    "v": 1,
                    "id": "click-1",
                    "action": "click",
                    "target": {
                        "kind": "window",
                        "address": "0xabc",
                        "observation_seq": 1,
                    },
                    "x": 0.5,
                    "y": 0.5,
                    "button": "left",
                    "count": 1,
                    "effect": "unknown",
                    "timeout_ms": 1500,
                }
            )

    model = Model()
    daemon = FakeDaemonTransport()
    daemon.seq = 1
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(Path("/tmp") / "skynet-test-budget-session"),
        model=model,
        visual_observer=Observer(),
        fixture_state_provider=lambda: {"compose_open": True, "selected": ""},
    )
    result = session.run_instruction(
        "impossible",
        expects=expects_from_payload(
            {"fixture_state": {"compose_open": True, "selected": "item-7"}}
        ),
        max_steps=1,
    )
    assert result.ok is False
    assert "step budget" in (result.error or "")
    assert model.calls == 1


@pytest.mark.parametrize("error", [TimeoutError, BrokenPipeError, ConnectionResetError])
def test_agent_service_phase_send_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=make_audit(tmp_path),
    )
    response = {"id": "1", "ok": True, "result": {}}
    attempts = []

    def send_frame(_conn: JsonlConnection, frame: dict[str, Any]) -> None:
        attempts.append(frame)
        if "phase" in frame:
            raise error

    def dispatch(_id, _op, _payload, *, on_phase):
        on_phase("acting")
        on_phase("verifying")
        return response

    monkeypatch.setattr(JsonlConnection, "send_frame", send_frame)
    monkeypatch.setattr(service, "dispatch", dispatch)
    client, server = socket.socketpair()
    with client:
        client.sendall(b'{"id":"1","op":"agent.do","payload":{"stream_phases":true}}\n')
        service._serve_client_socket(server)

    expected = [{"id": "1", "phase": "acting"}]
    if error is TimeoutError:
        expected.append(response)
    assert attempts == expected


def test_agent_service_rejects_invalid_visual_budgets(tmp_path: Path) -> None:
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        control_socket=tmp_path / "control.sock",
        stop_socket=tmp_path / "stop.sock",
    )
    for payload in ({"max_steps": 0}, {"max_steps": 13}, {"max_seconds": 0}):
        response = service._handle_do("req", {"instruction": "click", **payload})
        assert response["ok"] is False
        assert response["error"]["code"] == "invalid_request"


def test_cli_reports_confirmation_pending(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    response = {"ok": True, "result": {"ok": False, "error": "confirmation_pending"}}
    monkeypatch.setattr("skynet_agent.cli.send_agent_request", lambda *args, **kwargs: response)
    args = ["do", "take a screenshot", "--agent-socket", "/unused.sock"]

    assert cli_main(args) == 1
    assert (
        capsys.readouterr().err == "Review the confirmation window. Approve or press Esc to deny.\n"
    )

    assert cli_main([*args, "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == response
    assert captured.err == ""


def test_session_records_confirmation_pending(tmp_path: Path) -> None:
    class ConfirmDaemon(FakeDaemonTransport):
        def propose(self, action: dict[str, Any]) -> dict[str, Any]:
            self.requests.append(("action.propose", action))
            return {
                "ok": True,
                "result": {
                    "decision": "confirm",
                    "reason": "consequential_action",
                    "action_id": action["id"],
                    "pending": True,
                    "confirmation_session_id": "conf-42",
                },
            }

    daemon = ConfirmDaemon()
    session = AgentSession(daemon=daemon, router=Router(), audit=make_audit(tmp_path))
    result = session.run_instruction("send fixture draft draft-1 to team@example.com")
    assert result.ok is False
    assert result.error == "confirmation_pending"
    assert result.details.get("confirmation_session_id") == "conf-42"
    assert session.state == "idle"


def test_doctor_report_redacts_paths_and_rejects_remote_model_or_proxy(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    fake_home = tmp_path / "secret_home"
    fake_home.mkdir()
    fake_runtime = tmp_path / "secret_runtime"
    skynet_dir = fake_runtime / "skynet"
    skynet_dir.mkdir(parents=True, mode=0o700)
    (fake_runtime / "wayland-1").write_text("", encoding="utf-8")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    agent_sock = skynet_dir / "agent.sock"
    sock.bind(str(agent_sock))
    os.chmod(agent_sock, 0o600)

    probe = tmp_path / "skynet-probe"
    probe.write_text(
        "#!/bin/sh\n"
        'printf \'{"capabilities":{"screencopy":true,"layer_shell":true},'
        '"globals":[{"interface":"zwlr_screencopy_manager_v1"},'
        '{"interface":"zwlr_layer_shell_v1"}],"missing_native_input":[]}\\n\'\n',
        encoding="utf-8",
    )
    os.chmod(probe, 0o700)

    try:
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(fake_runtime))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
        monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "")
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.delenv("ALL_PROXY", raising=False)
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.delenv("https_proxy", raising=False)
        monkeypatch.delenv("all_proxy", raising=False)
        monkeypatch.delenv("SKYNET_MODEL_ENDPOINT", raising=False)

        rc = cli_main(
            [
                "doctor",
                "--agent-socket",
                str(agent_sock),
                "--probe-bin",
                str(probe),
                "--report",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["redacted"] is True
        assert "uinput" not in captured.out.lower()
        assert str(fake_runtime) not in captured.out
        assert str(fake_home) not in captured.out
        assert "<runtime>" in captured.out

        monkeypatch.setenv("SKYNET_MODEL_ENDPOINT", "https://remote.example.com/v1")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
        rc_bad = cli_main(
            [
                "doctor",
                "--agent-socket",
                str(agent_sock),
                "--probe-bin",
                str(probe),
                "--json",
            ]
        )
        bad_out = capsys.readouterr().out
        bad_payload = json.loads(bad_out)
        assert rc_bad == 1
        assert bad_payload["ok"] is False
        assert bad_payload["checks"]["model"]["status"] == "fail"
        assert bad_payload["checks"]["isolation"]["status"] == "fail"
    finally:
        sock.close()


def test_systemd_agent_unit_hardening_directives() -> None:
    unit_path = Path(__file__).resolve().parents[2] / "config" / "skynet-agent-local.service"
    text = unit_path.read_text(encoding="utf-8")
    for required in (
        "Type=notify",
        "ExecStart=/usr/bin/skynet serve",
        "PrivateNetwork=yes",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "StateDirectory=skynet",
        "RuntimeDirectory=skynet",
        "PrivateTmp=yes",
        "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    ):
        assert required in text, f"missing systemd directive: {required}"


def test_agent_service_defaults_live_daemon_stop_sockets(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("SKYNET_STOP_SOCKET", raising=False)
    live_service = AgentService()
    assert live_service._control_socket == tmp_path / "skynet" / "control.sock"
    assert live_service._stop_socket == tmp_path / "skynet" / "skynet-stop.sock"


def test_doctor_fails_on_missing_capture_or_layer_shell_or_model_creds(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    runtime = tmp_path / "rt"
    skynet_dir = runtime / "skynet"
    skynet_dir.mkdir(parents=True, mode=0o700)
    (runtime / "wayland-1").write_text("", encoding="utf-8")
    agent_sock = skynet_dir / "agent.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(agent_sock))
    os.chmod(agent_sock, 0o600)

    bad_probe = tmp_path / "skynet-probe-no-cap"
    bad_probe.write_text(
        "#!/bin/sh\n"
        'printf \'{"capabilities":{"screencopy":false,"layer_shell":false},'
        '"globals":[],"missing_native_input":[]}\\n\'\n',
        encoding="utf-8",
    )
    os.chmod(bad_probe, 0o700)
    try:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
        monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "")
        monkeypatch.setenv("SKYNET_MODEL_ENDPOINT", "http://user:pass@127.0.0.1:8080")
        rc = cli_main(
            [
                "doctor",
                "--agent-socket",
                str(agent_sock),
                "--probe-bin",
                str(bad_probe),
                "--json",
            ]
        )
        out = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert out["checks"]["capture_and_overlay"]["status"] == "fail"
        assert out["checks"]["model"]["status"] == "fail"
    finally:
        sock.close()


@pytest.mark.parametrize("sealed", [True, False])
def test_socket_daemon_peer_get_frame_reads_memfd_and_releases_lease(
    tmp_path: Path, sealed: bool
) -> None:
    from skynet_agent.protocol import ProtocolError
    from skynet_agent.session import SocketDaemonPeer

    socket_path = tmp_path / "daemon.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    os.chmod(socket_path, 0o600)
    server.listen(1)
    pixels = bytes([1, 2, 3, 255, 4, 5, 6, 255, 7, 8, 9, 255, 10, 11, 12, 255])
    observed: list[dict[str, Any]] = []

    def serve() -> None:
        connection, _ = server.accept()
        with connection:
            transport = JsonlConnection(connection)
            for _ in range(3):
                with transport.recv_frame() as frame:
                    request = frame.value
                observed.append(request)
                op = request["op"]
                if op == "session.start":
                    transport.send_frame(
                        {
                            "id": request["id"],
                            "ok": True,
                            "result": {"session_handle": {"id": "sess-frame"}},
                        }
                    )
                elif op == "frame.get":
                    fd = os.memfd_create("skynet-test-frame", flags=os.MFD_ALLOW_SEALING)
                    try:
                        os.write(fd, pixels)
                        if sealed:
                            fcntl.fcntl(fd, getattr(fcntl, "F_ADD_SEALS", 1033), 0x0F)
                        os.lseek(fd, 0, os.SEEK_SET)
                        transport.send_frame(
                            {
                                "id": request["id"],
                                "ok": True,
                                "result": {
                                    "fd_index": 0,
                                    "lease": "lease-1",
                                    "seq": 7,
                                    "target": {
                                        "kind": "window",
                                        "address": "0xabc",
                                        "observation_seq": 7,
                                    },
                                    "width": 2,
                                    "height": 2,
                                    "stride": 8,
                                    "format": "BGRA",
                                    "ts": 1.0,
                                },
                            },
                            fds=[fd],
                        )
                    finally:
                        os.close(fd)
                elif op == "frame.release":
                    transport.send_frame(
                        {
                            "id": request["id"],
                            "ok": True,
                            "result": {"released": True, "seq": 7},
                        }
                    )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        peer = SocketDaemonPeer(socket_path)
        assert peer.connect_and_start() == "sess-frame"
        if sealed:
            frame = peer.get_frame(fresh_after_seq=6, max_width=1280)
            assert frame["image"] == pixels
            assert frame["width"] == 2 and frame["height"] == 2
            assert frame["target"]["address"] == "0xabc"
        else:
            with pytest.raises(ProtocolError, match="mandatory frame seals"):
                peer.get_frame(fresh_after_seq=6, max_width=1280)
        assert peer.sealed_frames_received == int(sealed)
        peer.close(end_session=False)
        thread.join(timeout=3.0)
    finally:
        server.close()

    assert [item["op"] for item in observed] == ["session.start", "frame.get", "frame.release"]
    assert observed[1]["payload"] == {"fresh_after_seq": 6, "max_width": 1280}
    assert observed[2]["payload"] == {"lease": "lease-1", "seq": 7}


def test_doctor_validates_models_lock_and_rejects_invalid_lock(tmp_path: Path) -> None:
    import unittest.mock

    from skynet_agent.doctor import run_doctor

    with unittest.mock.patch.dict(
        "os.environ",
        {"XDG_RUNTIME_DIR": str(tmp_path / "empty-runtime")},
        clear=True,
    ):
        repo_report = run_doctor()
    assert repo_report["checks"]["model"]["status"] == "pass"
    lock_reported = repo_report["checks"]["model"]["models_lock"]
    assert isinstance(lock_reported, str) and lock_reported.endswith("config/models.lock")

    bad_lock = tmp_path / "models.lock"
    bad_lock.write_text("{}\n", encoding="utf-8")
    with unittest.mock.patch.dict(
        "os.environ",
        {
            "SKYNET_MODELS_LOCK": str(bad_lock),
            "XDG_RUNTIME_DIR": str(tmp_path / "empty-runtime"),
        },
        clear=True,
    ):
        bad_report = run_doctor()
    assert bad_report["ok"] is False
    assert bad_report["checks"]["model"]["status"] == "fail"

    with unittest.mock.patch.dict(
        "os.environ",
        {
            "SKYNET_MODELS_LOCK": str(tmp_path / "missing.lock"),
            "XDG_RUNTIME_DIR": str(tmp_path / "empty-runtime"),
        },
        clear=True,
    ):
        missing_report = run_doctor()
    assert missing_report["ok"] is False
    assert missing_report["checks"]["model"]["status"] == "fail"


def test_doctor_checks_installed_agent_unit_private_network(tmp_path: Path) -> None:
    import unittest.mock

    from skynet_agent.doctor import _check_isolation

    fake_systemctl = tmp_path / "systemctl"

    def _fake_which(name: str) -> str | None:
        return str(fake_systemctl) if name == "systemctl" else None

    def _write_show(load_state: str, private_network: str) -> None:
        fake_systemctl.write_text(
            "#!/bin/sh\n"
            f"echo 'LoadState={load_state}'\n"
            "echo 'IPAddressDeny=any'\n"
            f"echo 'PrivateNetwork={private_network}'\n"
            "echo 'ProtectSystem=strict'\n",
            encoding="utf-8",
        )
        fake_systemctl.chmod(0o755)

    with (
        unittest.mock.patch("shutil.which", side_effect=_fake_which),
        unittest.mock.patch.dict("os.environ", {}, clear=True),
    ):
        _write_show("loaded", "no")
        failed = _check_isolation()
        assert failed["status"] == "fail"
        assert failed["systemd_load_state"] == "loaded"
        assert failed["systemd_private_network"] == "no"

        _write_show("not-found", "no")
        uninstalled = _check_isolation()
        assert uninstalled["status"] == "pass"
        assert uninstalled["systemd_load_state"] == "not-found"

        _write_show("loaded", "yes")
        hardened = _check_isolation()
        assert hardened["status"] == "pass"
        assert hardened["systemd_private_network"] == "yes"


def test_default_timeouts_align_with_daemon_ttl_and_max_seconds(tmp_path: Path) -> None:
    import inspect

    from skynet_agent.cli import build_parser
    from skynet_agent.loop import VisualLoop
    from skynet_agent.service import AgentService, send_agent_request

    loop_sig = inspect.signature(VisualLoop.__init__)
    assert loop_sig.parameters["confirmation_timeout_s"].default >= 20.0

    service_sig = inspect.signature(AgentService.__init__)
    assert service_sig.parameters["request_timeout"].default >= 330.0

    send_sig = inspect.signature(send_agent_request)
    assert send_sig.parameters["timeout"].default >= 330.0

    parser = build_parser()
    assert parser.parse_args(["do", "hello"]).timeout >= 330.0
    assert parser.parse_args(["serve"]).timeout >= 330.0


def test_agent_service_make_vlm_client_uses_models_lock_override(tmp_path: Path) -> None:
    import unittest.mock

    import pytest

    from skynet_agent.service import AgentService

    missing_lock = tmp_path / "missing.lock"
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        model_socket=tmp_path / "llama.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    with (
        unittest.mock.patch.dict("os.environ", {"SKYNET_MODELS_LOCK": str(missing_lock)}),
        pytest.raises(FileNotFoundError, match="models.lock"),
    ):
        service._make_vlm_client()


def test_jsonl_connection_closes_all_fds_on_cumulative_fd_overflow() -> None:
    import array
    import os
    import socket

    import pytest

    from skynet_agent.protocol import MAX_FDS_PER_FRAME, ProtocolError

    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        receiver = JsonlConnection(right)
        read_fds: list[int] = []
        write_fds: list[int] = []
        for _ in range(MAX_FDS_PER_FRAME + 1):
            r_fd, w_fd = os.pipe()
            read_fds.append(r_fd)
            write_fds.append(w_fd)
        try:
            first_batch = array.array("i", read_fds[:MAX_FDS_PER_FRAME])
            second_batch = array.array("i", read_fds[MAX_FDS_PER_FRAME:])
            # Send two split chunks without newline so pending_fds accumulates across recvmsg.
            left.sendmsg([b'{"ok":'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, first_batch)])
            left.sendmsg([b"true}\n"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, second_batch)])
            captured_pending: list[int] = []
            orig_close_pending = receiver.close_pending

            def spy_close_pending() -> None:
                captured_pending.extend(receiver._pending_fds)
                orig_close_pending()

            receiver.close_pending = spy_close_pending  # type: ignore[method-assign]
            with pytest.raises(ProtocolError) as exc_info:
                receiver.recv_frame()
            assert exc_info.value.code == "unsupported_descriptor"
            assert receiver._pending_fds == []
            for fd in captured_pending:
                with pytest.raises(OSError):
                    os.fstat(fd)
        finally:
            for fd in read_fds + write_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize(
    "initial_ws,move_works,steps", [(2, True, 1), (1, True, 2), (1, False, 2), (1, True, 1)]
)
def test_launch_verifies_mapped_address_even_if_focus_changes(
    tmp_path: Path, initial_ws: int, move_works: bool, steps: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = "skynet-launch-123-456-1.service"
    read_text = Path.read_text

    def cgroup(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == "cgroup":
            suffix = "" if path.parent.name == "456" else "-other"
            return f"0::/user.slice/app.slice/{unit}{suffix}\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", cgroup)

    class AsyncLaunch(MonitorDaemon):
        polls = 0
        mapped_ws = initial_ws

        def propose(self, action: dict[str, Any]) -> dict[str, Any]:
            response = super().propose(action)
            if action["action"] == "adapter.launch":
                response["result"]["detail"] = {"pid": 0, "unit": unit}
            else:
                assert action["action"] == "adapter.workspace"
                assert action["parameters"] == {"class": "firefox", "workspace": 2}
                if move_works:
                    self.mapped_ws = 2
            return response

        def get_context(self) -> dict[str, Any]:
            ctx = super().get_context()
            # Existing Firefox and an unrelated new Firefox cannot satisfy the launch.
            ctx["clients"][0].update({"class": "firefox", "workspace": 2, "pid": 123})
            if self.requests:
                self.polls += 1
                ctx["active"].update({"class": "foot", "workspace": 1})
                ctx["clients"].append(
                    {"address": "0xbbb", "class": "firefox", "workspace": 2, "pid": 999}
                )
                if self.polls > 1:
                    if initial_ws == 1:
                        ctx["clients"].clear()
                    ctx["clients"].append(
                        {
                            "address": "0xdef",
                            "class": "Firefox",
                            "workspace": self.mapped_ws,
                            "pid": 456,
                        }
                    )
            return ctx

    daemon = AsyncLaunch()
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(tmp_path),
        max_launch_wait_s=0.15,
        verify_poll_interval_s=0.01,
    )
    result = session.run_instruction("open firefox on workspace 2", max_steps=steps)
    assert result.ok is (initial_ws == 2 or (move_works and steps == 2))
    assert daemon.polls >= 2
    assert len(daemon.requests) == result.executed_actions == steps


def test_launch_accepts_reverse_dns_window_class_corroborated_by_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = "skynet-launch-123-456-1.service"
    read_text = Path.read_text

    def cgroup(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == "cgroup" and path.parent.name == "456":
            return f"0::/user.slice/app.slice/{unit}\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", cgroup)

    class ReverseDnsLaunch(MonitorDaemon):
        def propose(self, action: dict[str, Any]) -> dict[str, Any]:
            response = super().propose(action)
            response["result"]["detail"] = {
                "command": "nautilus",
                "executable": "/usr/bin/nautilus",
                "workspace": 3,
                "pid": 0,
                "unit": unit,
            }
            return response

        def get_context(self) -> dict[str, Any]:
            ctx = super().get_context()
            if self.requests:
                client = {
                    "address": "0xdef",
                    "class": "org.gnome.Nautilus",
                    "workspace": 3,
                    "pid": 456,
                }
                ctx["clients"].append(client)
                ctx["active"] = client
            return ctx

    daemon = ReverseDnsLaunch()
    session = AgentSession(
        daemon=daemon,
        router=Router(),
        audit=make_audit(tmp_path),
        max_launch_wait_s=0,
    )
    result = session.run_instruction("open nautilus on workspace 3")
    assert result.ok, result.error


@pytest.mark.parametrize(
    "case",
    [
        "child",
        "unit",
        "no_receipt",
        "existing",
        "other_pid",
        "spoof",
        "gone",
        "wrapper",
        "wrapper_trampoline",
        "wrapper_trampoline_bin_argv",
        "direct_trampoline",
        "direct_trampoline_bin_argv",
        "wrapper_ambiguous",
        "wrapper_pid_swap",
        "wrapper_inode_swap",
        "wrapper_wrong_argv",
        "wrong_workspace",
        "background",
        "hidden",
        "two_new",
    ],
)
def test_single_instance_launch_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    owner = os.getpid()
    exe = tmp_path / "nautilus"
    running_exe = Path("/proc/self/exe").resolve()
    delegate = tmp_path / "app"
    if case == "spoof":
        exe.touch()
    elif case in {"direct_trampoline", "direct_trampoline_bin_argv"}:
        exe.write_bytes(b"\x7fELF" + b"\0" * 5000)
        exe.chmod(0o755)
        (tmp_path / "nautilus-bin").symlink_to(running_exe)
    elif case.startswith("wrapper"):
        exe.write_text(f'#!/bin/sh\nexec {delegate} "$@"\n')
        if case in {"wrapper_trampoline", "wrapper_trampoline_bin_argv"}:
            delegate.touch()
            (tmp_path / "app-bin").symlink_to(running_exe)
        else:
            delegate.symlink_to(running_exe)
    else:
        exe.symlink_to(running_exe)
    stat = Path.stat
    read_bytes = Path.read_bytes
    owner_proc = Path(f"/proc/{owner}")

    def proc_stat(path: Path, **kwargs: Any) -> os.stat_result:
        if case == "wrapper_ambiguous" and path in {
            Path(f"/proc/{owner + 1}"),
            Path(f"/proc/{owner + 1}/exe"),
        }:
            path = owner_proc / "exe" if path.name == "exe" else owner_proc
        if daemon.requests:
            if path == owner_proc / "exe" and case == "gone":
                raise FileNotFoundError
            if path == owner_proc / "exe" and case == "wrapper_inode_swap":
                path = exe
            if path == owner_proc and case == "wrapper_pid_swap":
                path = tmp_path
        return stat(path, **kwargs)

    def proc_read(path: Path) -> bytes:
        if (
            case.startswith("wrapper")
            or case in {"direct_trampoline", "direct_trampoline_bin_argv"}
        ) and path in {
            owner_proc / "cmdline",
            Path(f"/proc/{owner + 1}/cmdline"),
        }:
            if case == "direct_trampoline_bin_argv":
                argv0 = tmp_path / "nautilus-bin"
            elif case == "wrapper_trampoline_bin_argv":
                argv0 = tmp_path / "app-bin"
            elif case in {"wrapper_wrong_argv", "direct_trampoline"}:
                argv0 = exe
            else:
                argv0 = delegate
            return os.fsencode(argv0) + b"\0--new-window\0"
        return read_bytes(path)

    monkeypatch.setattr(Path, "stat", proc_stat)
    monkeypatch.setattr(Path, "read_bytes", proc_read)

    class RunningApp(MonitorDaemon):
        def propose(self, action: dict[str, Any]) -> dict[str, Any]:
            assert action["action"] == "adapter.launch"
            response = super().propose(action)
            response["result"]["detail"] = {
                "command": "nautilus",
                "executable": str(exe),
                "workspace": 3,
                "pid": 0 if case in {"unit", "no_receipt"} else owner + 10,
                "unit": "skynet-launch-123-456-1.service" if case == "unit" else None,
            }
            return response

        def get_context(self) -> dict[str, Any]:
            ctx = super().get_context()
            old = {"address": "0xabc", "class": "nautilus", "workspace": 3, "pid": owner}
            new = dict(old, address="0xdef")
            ctx["clients"] = [old]
            ctx["active"] = old
            if case == "wrapper_ambiguous":
                ctx["clients"].append(dict(old, address="0xaaa", pid=owner + 1))
            if self.requests:
                if case == "other_pid":
                    new["pid"] = owner + 1
                if case == "wrong_workspace":
                    new["workspace"] = 4
                if case == "hidden":
                    new["hidden"] = True
                ctx["clients"].append(new)
                if case == "two_new":
                    ctx["clients"].append(dict(new, address="0xf00"))
                if case != "background":
                    ctx["active"] = new
            return ctx

    daemon = RunningApp()
    session = AgentSession(
        daemon=daemon, router=Router(), audit=make_audit(tmp_path), max_launch_wait_s=0
    )
    if case == "existing":
        # This window arrived between routing and the final pre-dispatch check.
        def probe() -> dict[str, Any]:
            ctx = daemon.get_context()
            ctx["clients"].append(dict(ctx["active"], address="0xdef"))
            return ctx

        session.set_pre_dispatch_context_probe(probe)
    result = session.run_instruction("open nautilus on workspace 3")
    assert result.ok == (
        case
        in {
            "child",
            "unit",
            "wrapper",
            "wrapper_trampoline",
            "wrapper_trampoline_bin_argv",
            "direct_trampoline",
            "direct_trampoline_bin_argv",
        }
    )
    assert len(daemon.requests) == result.executed_actions == 1
    assert result.model_calls == 0


def test_unknown_execution_is_not_a_success(tmp_path: Path) -> None:
    class MissingOutcome(FakeDaemonTransport):
        def propose(self, action: dict[str, Any]) -> dict[str, Any]:
            self.requests.append(action)
            return {"ok": True, "result": {"decision": "allow"}}

    audit = make_audit(tmp_path)
    daemon = MissingOutcome()
    session = AgentSession(daemon=daemon, router=Router(), audit=audit)
    result = session.run_instruction("open firefox on workspace 2")
    assert not result.ok and result.state == "paused"
    assert not session.run_instruction("focus firefox").ok
    assert len(daemon.requests) == 1
    assert '"ok":true' not in audit.path.read_text()
    assert make_audit(tmp_path).is_blocked
    assert '"kind":"in_doubt"' in audit.path.read_text()


def test_structured_audit_sync_failure_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = make_audit(tmp_path)
    daemon = FakeDaemonTransport()
    session = AgentSession(daemon=daemon, router=Router(), audit=audit)

    def fail_sync(**kwargs: Any) -> None:
        raise OSError("sync failed")

    monkeypatch.setattr(audit, "after_result", fail_sync)
    result = session.run_instruction("open firefox on workspace 2")
    assert not result.ok and result.state == "paused"
    assert not session.run_instruction("focus firefox").ok
    assert len(daemon.requests) == 1
    assert make_audit(tmp_path).is_blocked


def test_agent_service_does_not_report_resume_before_audit_review(tmp_path: Path) -> None:
    audit = make_audit(tmp_path)
    daemon = FakeDaemonTransport()
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        daemon_factory=lambda: (daemon, "session"),
        audit=audit,
    )
    audit.before_propose(session_id="session", action_id="lost", action={}, target={})
    response = service.dispatch("1", "agent.resume", {})
    assert not response["ok"] and response["error"]["code"] == "in_doubt"
    status = service.dispatch("2", "agent.status", {})["result"]
    assert status["in_doubt"] and status["state"] == "paused"
    denied = service.dispatch("3", "agent.do", {"instruction": "focus firefox"})
    assert not denied["ok"] and denied["error"]["code"] == "in_doubt"
    assert not daemon.requests
    audit.resolve_in_doubt("reviewed unknown action")
    assert service.dispatch("4", "agent.resume", {})["result"]["resumed"]
    assert not service.dispatch("5", "agent.status", {})["result"]["in_doubt"]
