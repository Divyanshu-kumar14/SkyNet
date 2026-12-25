"""Exercise service health on a real, private filesystem socket."""

from pathlib import Path

from skynet_agent.audit import AgentAudit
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
