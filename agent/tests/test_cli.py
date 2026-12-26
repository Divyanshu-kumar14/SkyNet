import json
from pathlib import Path

import pytest

from skynet_agent.cli import main


def test_status_has_no_local_fallback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent.sock"
    assert main(["status", "--json", "--agent-socket", str(missing)]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is False and reply["error"]["code"] == "ipc_error"
    assert not missing.exists()


def test_serve_refuses_routed_namespace_before_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("skynet_agent.cli.network_namespace_isolated", lambda: False)
    path = tmp_path / "agent.sock"
    assert main(["serve", "--agent-socket", str(path)]) == 2
    assert not path.exists()


@pytest.mark.parametrize("as_json", [False, True])
def test_do_reports_phases_and_confirmation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    as_json: bool,
) -> None:
    import socket
    import threading
    from collections.abc import Callable
    from typing import Any

    from skynet_agent.service import AgentService

    path = tmp_path / "agent.sock"
    service = AgentService(agent_socket=path)
    phases = ["observing", "proposing", "pointing", "acting", "confirming"]
    received = []
    result = {"ok": False, "route_kind": "fallback_vision", "error": "confirmation_pending"}

    def handle_do(
        req_id: str, payload: dict[str, Any], *, on_phase: Callable[[str], None] | None = None
    ) -> dict[str, Any]:
        received.append(payload)
        if on_phase is not None:
            for phase in phases:
                on_phase(phase)
        return {"id": req_id, "ok": True, "result": result}

    monkeypatch.setattr(service, "_handle_do", handle_do)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen(1)

        def reply() -> None:
            client, _ = listener.accept()
            service._serve_client_socket(client)

        worker = threading.Thread(target=reply, daemon=True)
        worker.start()
        args = ["do", "click Compose", "--agent-socket", str(path), "--timeout", "2"]
        assert main([*args, "--json"] if as_json else args) == 1
        worker.join(2)
    captured = capsys.readouterr()
    assert received[0]["wait_for_confirmation"] is False
    assert received[0].get("stream_phases", False) is not as_json
    if as_json:
        assert json.loads(captured.out)["result"] == result
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert captured.err.splitlines() == phases + [
            "confirmation pending — approve or cancel on the overlay",
        ]


@pytest.mark.parametrize("ok", [True, False])
def test_resume_task_is_explicit_thin_ipc(tmp_path, monkeypatch, capsys, ok):
    requests = []

    def send(path, op, payload, **kwargs):
        requests.append((op, payload, kwargs))
        return {"ok": True, "result": {"ok": ok, "executed_actions": 2}}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", send)
    task_id = "a" * 32
    assert main(
        ["resume", "--task", task_id, "--agent-socket", str(tmp_path / "unused"), "--json"]
    ) == (0 if ok else 1)
    assert requests[0][0:2] == ("agent.continue", {"task_id": task_id})
    assert json.loads(capsys.readouterr().out)["result"]["ok"] is ok
