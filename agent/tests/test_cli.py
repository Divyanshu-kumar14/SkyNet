import json
from pathlib import Path

import pytest

from skynet_agent.cli import main


def test_ask_streams_read_only_reply(tmp_path, capsys, monkeypatch):
    def request(path, op, payload, *, on_text, **kwargs):
        assert path == tmp_path / "agent.sock"
        assert op == "agent.send"
        assert payload == {"text": "What does that error mean?", "read_only": True}
        on_text("Here is ")
        on_text("the explanation.")
        return {"ok": True}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", request)
    assert (
        main(["ask", "--agent-socket", str(tmp_path / "agent.sock"), "What does that error mean?"])
        == 0
    )
    assert capsys.readouterr().out == "Here is the explanation.\n"


def test_status_has_no_local_fallback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent.sock"
    assert main(["status", "--json", "--agent-socket", str(missing)]) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] is False and reply["error"]["code"] == "ipc_error"
    assert not missing.exists()


def test_capabilities_uses_service_catalog(tmp_path, capsys, monkeypatch):
    def request(path, op, payload, **kwargs):
        assert path == tmp_path / "agent.sock"
        assert op == "agent.capabilities"
        assert payload == {}
        return {"ok": True, "result": {"actions": []}}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", request)
    assert main(["capabilities", "--agent-socket", str(tmp_path / "agent.sock")]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == {"actions": []}


def test_prepare_and_submit_reviewed_plan(tmp_path, capsys, monkeypatch):
    socket_path = tmp_path / "agent.sock"
    submission = {
        "instruction": "Go to workspace two",
        "steps": [{"instruction": "switch to workspace 2", "expect": {"workspace": 2}}],
        "expect": {"workspace": 2},
        "wait_for_confirmation": True,
    }

    def request(path, op, payload, **kwargs):
        assert path == socket_path
        if op == "agent.prepare_plan":
            assert payload["instruction"] == submission["instruction"]
            if "derive_expect" in payload:
                assert payload == {"instruction": submission["instruction"], "derive_expect": True}
            else:
                assert payload["expect"] == submission["expect"]
            return {"ok": True, "result": {"submission": submission}}
        assert op == "agent.submit" and payload == submission
        return {"ok": True, "result": {"task_id": "test"}}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", request)
    args = ["--agent-socket", str(socket_path)]
    assert (
        main(["prepare-plan", *args, submission["instruction"], "--expect", '{"workspace": 2}'])
        == 0
    )
    preview = tmp_path / "plan.json"
    preview.write_text(capsys.readouterr().out)
    assert main(["submit-plan", *args, str(preview)]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["task_id"] == "test"
    assert main(["prepare-plan", *args, submission["instruction"], "--derive-expect"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["submission"] == submission


def test_append_reviewed_checkpoint_segment(tmp_path, monkeypatch):
    steps = [{"instruction": "switch to workspace 3", "expect": {"workspace": 3}}]

    def request(path, op, payload, **kwargs):
        if op in {"agent.pause_task", "agent.resume_task"}:
            assert payload == {"task_id": "task-id"}
            return {"ok": True}
        assert op == "agent.modify"
        assert payload == {
            "task_id": "task-id",
            "expected_revision": 2,
            "operation": "append_steps",
            "value": steps,
        }
        return {"ok": True}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", request)
    for command in ("pause-task", "resume-task"):
        assert main([command, "task-id", "--agent-socket", str(tmp_path / "agent.sock")]) == 0
    assert (
        main(
            [
                "modify",
                "--agent-socket",
                str(tmp_path / "agent.sock"),
                "--task-id",
                "task-id",
                "--revision",
                "2",
                "append_steps",
                json.dumps(steps),
            ]
        )
        == 0
    )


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
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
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
        assert captured.err.splitlines() == [
            "Checking the current screen…",
            "Asking the local model what to do next…",
            "Highlighting the proposed target…",
            "Performing the approved or permitted action…",
            "Waiting for your decision in the confirmation window…",
            "Review the confirmation window. Approve or press Esc to deny.",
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


def test_resume_reports_audit_gate_instead_of_empty_state(monkeypatch, capsys):
    def send(*args, **kwargs):
        return {
            "ok": False,
            "error": {
                "code": "in_doubt",
                "message": "unknown outcome requires explicit audit review",
            },
        }

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", send)
    assert main(["resume"]) == 1
    out = capsys.readouterr()
    assert not out.out
    assert "Review the audit journal" in out.err


def test_stop_reports_daemon_ack_and_keeps_unconfirmed_stop_nonzero(monkeypatch, capsys, tmp_path):
    def send(*args, **kwargs):
        return {"ok": True, "result": {"stopped": True, "daemon_acknowledged": True}}

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", send)
    assert main(["stop"]) == 0
    assert "daemon acknowledged" in capsys.readouterr().out

    monkeypatch.setattr(
        "skynet_agent.cli.send_agent_request",
        lambda *a, **kw: {"ok": True, "result": {"stopped": False}},
    )
    assert main(["stop", "--agent-socket", str(tmp_path / "agent.sock")]) == 1
    assert "stop unconfirmed" in capsys.readouterr().err


def test_voice_requires_an_interactive_terminal(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert main(["voice"]) == 2
    assert "interactive terminal" in capsys.readouterr().err


def test_async_do_cancel_tasks_and_task_status_thin_ipc(monkeypatch, capsys, tmp_path):
    calls: list[tuple[str, dict[str, object], object]] = []

    def send(path, op, payload=None, **kwargs):
        calls.append((op, dict(payload or {}), kwargs.get("on_phase")))
        if op == "agent.submit":
            return {"ok": True, "result": {"task_id": "t1", "state": "queued"}}
        if op == "agent.cancel":
            return {
                "ok": True,
                "result": {
                    "task_id": "t1",
                    "state": "cancelling",
                    "ack_ms": 0.12,
                    "in_flight_at_cancel": True,
                },
            }
        if op == "agent.tasks":
            return {
                "ok": True,
                "result": {
                    "counts": {"active": 1, "queued": 0, "retained": 1, "max_retained": 256},
                    "tasks": [
                        {
                            "task_id": "t1",
                            "state": "cancelling",
                            "phase": "proposing",
                            "generation": 1,
                        }
                    ],
                },
            }
        if op == "agent.task_status":
            return {
                "ok": True,
                "result": {
                    "task_id": "t1",
                    "state": "cancelled",
                    "phase": "cancelled",
                    "generation": 1,
                    "ok": False,
                    "error_code": "user_cancel",
                },
            }
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr("skynet_agent.cli.send_agent_request", send)
    sock = str(tmp_path / "agent.sock")

    assert main(["do", "--async", "focus", "firefox", "--agent-socket", sock]) == 0
    assert "queued task_id=t1 state=queued" in capsys.readouterr().out
    assert main(["cancel", "t1", "--reason", "changed_mind", "--agent-socket", sock]) == 0
    assert "in-flight action may complete" in capsys.readouterr().out
    assert main(["tasks", "--limit", "5", "--agent-socket", sock]) == 0
    assert "active=1 queued=0 retained=1/256" in capsys.readouterr().out
    assert main(["task-status", "t1", "--agent-socket", sock]) == 0
    assert "state=cancelled" in capsys.readouterr().out

    assert calls == [
        (
            "agent.submit",
            {"instruction": "focus firefox", "wait_for_confirmation": False},
            None,
        ),
        ("agent.cancel", {"task_id": "t1", "reason": "changed_mind"}, None),
        ("agent.tasks", {"limit": 5}, None),
        ("agent.task_status", {"task_id": "t1"}, None),
    ]
