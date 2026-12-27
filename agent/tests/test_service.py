"""Exercise service health on a real, private filesystem socket."""

import json
import socket
import threading
from contextlib import ExitStack
from pathlib import Path

from skynet_agent.audit import AgentAudit
from skynet_agent.runtime import TaskOutcome
from skynet_agent.service import AgentService, send_agent_request


def test_status_counts_live_clients_and_does_not_start_a_session(tmp_path: Path) -> None:
    path = tmp_path / "agent.sock"
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "daemon-journal")
    service = AgentService(agent_socket=path, audit=audit, daemon_socket=tmp_path / "absent")
    service.start()
    try:
        reply = send_agent_request(path, "agent.status", timeout=2)
        assert reply["ok"] is True
        result = reply["result"]
        assert result["running"] is True and result["healthy"] is True
        assert result["active_connections"] == 1
        assert result["session_id"] is None
        assert result["sealed_frames_received"] == 0 and result["model_calls"] == 0
        assert result["journal_dir"] == str(audit.journal_dir)
        assert result["state_dir"] == str(tmp_path)
    finally:
        service.stop_serving()
    assert not path.exists()
    result = service.dispatch("status", "agent.status", {})["result"]
    assert not result["running"] and not result["healthy"]
    assert result["active_connections"] == 0


def test_desktop_preferences_persist(tmp_path: Path) -> None:
    def agent() -> AgentService:
        return AgentService(
            agent_socket=tmp_path / "agent.sock",
            daemon_socket=tmp_path / "daemon.sock",
            audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
        )

    service = agent()
    assert service.dispatch("settings", "agent.desktop_settings", {"background_queue_limit": 3})[
        "ok"
    ]
    assert service.dispatch("settings", "agent.desktop_settings", {"model_id": "jedi-3b-1080p"})[
        "ok"
    ]
    assert (
        service.dispatch("settings", "agent.desktop_settings", {"background_queue_limit": True})[
            "error"
        ]["code"]
        == "settings_unavailable"
    )

    reply = agent().dispatch("settings", "agent.desktop_settings", {})
    assert reply["result"]["background_queue_limit"] == 3
    assert reply["result"]["model_id"] == "jedi-3b-1080p"


def test_desktop_watch_bounds_revisions_cancellation_and_reconnect(tmp_path: Path) -> None:
    path = tmp_path / "agent.sock"
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    service = AgentService(
        agent_socket=path,
        audit=audit,
        daemon_socket=tmp_path / "absent",
        model_socket=tmp_path / "model.sock",
    )
    started, release = threading.Event(), threading.Event()

    def run(_context: object) -> TaskOutcome:
        started.set()
        release.wait(5)
        return TaskOutcome({}, False)

    def watch(stack: ExitStack):
        sock = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        sock.settimeout(3)
        sock.connect(str(path))
        sock.sendall(b'{"id":"desktop","op":"agent.desktop_watch"}\n')
        return stack.enter_context(sock.makefile("rb"))

    service.start()
    try:
        with ExitStack() as stack:
            one, two = watch(stack), watch(stack)
            first = json.loads(one.readline())
            assert first["revision"] == 1 and first["snapshot"]["tasks"] == []
            assert json.loads(two.readline())["revision"] == 1
            assert (
                json.loads(watch(stack).readline())["error"]["code"] == "desktop_watch_unavailable"
            )
            handle = service.supervisor.submit(run, source="desktop-test")
            assert started.wait(3)
            ack = send_agent_request(path, "agent.cancel", {"task_id": handle.task_id})
            assert ack["result"]["state"] == "cancelling"
            while True:
                reply = json.loads(one.readline())
                tasks = reply.get("snapshot", {}).get("tasks", [])
                if tasks and tasks[0]["state"] == "cancelling":
                    break
            assert reply["revision"] > first["revision"]
            task_revision = tasks[0]["revision"]
            release.set()
            assert handle.wait(3) is not None
            while True:
                reply = json.loads(one.readline())
                tasks = reply.get("snapshot", {}).get("tasks", [])
                if tasks and tasks[0]["state"] == "cancelled":
                    break
            assert tasks[0]["revision"] > task_revision
    finally:
        release.set()
        service.stop_serving()

    service.start()
    try:
        with ExitStack() as stack:
            snapshot = json.loads(watch(stack).readline())
            assert snapshot["revision"] == 1
    finally:
        service.stop_serving()
