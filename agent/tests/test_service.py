"""Exercise service health on a real, private filesystem socket."""

import json
import socket
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.intents import SemanticIntent
from skynet_agent.models.base import ModelResponseError
from skynet_agent.runtime import TaskOutcome
from skynet_agent.service import AgentService, send_agent_request
from skynet_agent.verify import Workspace


def test_unified_desktop_preparation_does_not_start_execution(tmp_path: Path) -> None:
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    conn = Mock()
    with (
        patch.object(service, "_handle_submit") as submit,
        patch.object(service, "_make_vlm_client") as model,
    ):
        for instruction in ("/do click Save", "/do open firefox"):
            service._serve_send(
                Mock(), conn, "desktop", {"text": instruction, "prepare_action": True}
            )
            reply = conn.send_frame.call_args.args[0]
            assert reply["ok"] is True
            assert reply["result"]["prepared_instruction"] == instruction.removeprefix("/do ")
            assert reply["result"]["needs_unmap"] is True
        submit.assert_not_called()
        model.assert_not_called()


@pytest.mark.parametrize(
    ("intent", "route"),
    [
        (SemanticIntent.DESKTOP_ACTION, "chat"),
        (SemanticIntent.COMPOUND_TASK, "chat"),
        (SemanticIntent.CLARIFICATION, "chat"),
        (SemanticIntent.REVISION, "chat"),
        (SemanticIntent.CONTROL, "chat"),
        (SemanticIntent.SCREEN_QUESTION, "perception_qa"),
        (SemanticIntent.TEACHING, None),
        (None, None),
    ],
)
def test_semantic_routing_is_read_only(
    tmp_path: Path, intent: SemanticIntent | None, route: str | None
) -> None:
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    classify = AsyncMock(return_value=intent)
    if intent is None:
        classify.side_effect = ModelResponseError("malformed result")
    conn = Mock()
    reader, writer = socket.socketpair()
    with (
        reader,
        writer,
        patch.object(service, "_make_vlm_client", return_value=Mock(classify_intent=classify)),
        patch.object(service, "_handle_submit") as submit,
        patch.object(service, "_serve_conversation") as conversation,
        patch.object(service, "_perception", Mock(mode="disabled")) as perception,
    ):
        service._serve_send(
            reader,
            conn,
            "semantic",
            {
                "text": "What about the second item?",
                "conversation": [{"user": "There are two files", "assistant": "Open one"}],
                "prepare_action": True,
            },
        )
        assert classify.await_args.args[:2] == (
            "What about the second item?",
            ["There are two files"],
        )
        submit.assert_not_called()
        perception.snapshot.assert_not_called()
        if route is None:
            conversation.assert_called_once()
            assert conversation.call_args.kwargs["route"] == "chat"
        else:
            conversation.assert_not_called()
            assert conn.send_frame.call_args.args[0]["result"] == {"route": route}
            assert conn.send_frame.call_args_list[0].args[0]["text"]


def test_read_only_send_cannot_start_known_action(tmp_path: Path) -> None:
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    conn = Mock()
    with (
        patch.object(service, "_handle_submit") as submit,
        patch.object(service, "_handle_background") as background,
        patch.object(service, "_make_vlm_client") as model,
    ):
        for text in ("/do click Save", "check system resources"):
            service._serve_send(Mock(), conn, "ask", {"text": text, "read_only": True})
            assert conn.send_frame.call_args.args[0]["result"] == {"route": "chat"}
        service._serve_send(Mock(), conn, "ask", {"text": "Close the other window"})
        assert conn.send_frame.call_args_list[-2].args[0]["text"].startswith("Please name")
        submit.assert_not_called()
        background.assert_not_called()
        model.assert_not_called()


@pytest.mark.parametrize("error_type", [TimeoutError, RuntimeError, OSError, ModelResponseError])
def test_semantic_fallback_logs_reason_without_request_content(tmp_path: Path, caplog, error_type):
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    reader, writer = socket.socketpair()
    with (
        reader,
        writer,
        patch.object(service, "_make_vlm_client", side_effect=error_type("private detail")),
        patch.object(service, "_serve_conversation") as conversation,
    ):
        service._serve_send(reader, Mock(), "fallback", {"text": "Explain a private topic"})
        conversation.assert_called_once()
    assert f"semantic_intent_fallback reason={error_type.__name__}" in caplog.text
    assert "private detail" not in caplog.text and "private topic" not in caplog.text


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


def test_plan_preview_and_reviewed_checkpoint_execution(tmp_path: Path) -> None:
    path = tmp_path / "agent.sock"
    service = AgentService(
        agent_socket=path,
        daemon_socket=tmp_path / "absent",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    generate = AsyncMock(return_value=["launch firefox on workspace 2", "switch to workspace 3"])
    completion = AsyncMock(return_value={"workspace": 3})

    def run(req_id, instruction, **kwargs):
        return TaskOutcome({"id": req_id, "ok": True, "result": {"ok": True}}, True)

    with (
        patch.object(service._router, "planning_apps", return_value={"firefox"}),
        patch.object(
            service,
            "_make_vlm_client",
            return_value=Mock(generate_task_steps=generate, generate_task_completion=completion),
        ),
        patch.object(service, "_run_do_task", side_effect=run) as execute,
    ):
        service.start()
        try:
            deterministic = send_agent_request(
                path, "agent.prepare_plan", {"instruction": "switch to workspace 2"}, timeout=2
            )
            assert deterministic["result"]["model_calls"] == 0
            generate.assert_not_awaited()
            explicit = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "switch to workspace 2", "derive_expect": True},
                timeout=2,
            )
            assert explicit["result"]["model_calls"] == 0
            assert explicit["result"]["submission"]["expect"] == {"workspace": 2}
            completion.assert_not_awaited()
            contradiction = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "switch to workspace 2", "expect": {"workspace": 3}},
                timeout=2,
            )
            assert contradiction["error"]["code"] == "unsupported_plan"
            generate.assert_not_awaited()
            preview = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "Put Firefox on two and go to three", "expect": {"workspace": 3}},
                timeout=2,
            )
            assert preview["ok"] is True and preview["result"]["requires_review"]
            assert preview["result"]["model_calls"] == 1
            execute.assert_not_called()
            submission = preview["result"]["submission"]
            assert submission["instruction"] == "Put Firefox on two and go to three"
            assert submission["wait_for_confirmation"] is True
            assert submission["expect"] == {"workspace": 3}
            completion.assert_not_awaited()
            objective = "Put Firefox on two and go to three"
            ordinary = send_agent_request(
                path, "agent.prepare_plan", {"instruction": objective}, timeout=2
            )
            assert ordinary["result"]["model_calls"] == 1
            assert "expect" not in ordinary["result"]["submission"]
            completion.assert_not_awaited()
            automatic = {"instruction": objective, "derive_expect": True}
            derived = send_agent_request(path, "agent.prepare_plan", automatic, timeout=2)
            assert derived["ok"] and derived["result"]["model_calls"] == 2
            assert derived["result"]["submission"] == submission
            assert completion.call_args.args[0] == objective
            for invalid in ({"workspace": 4}, {}):
                completion.return_value = invalid
                rejected = send_agent_request(path, "agent.prepare_plan", automatic, timeout=2)
                assert rejected["error"]["code"] == "unsupported_plan"
            submission = derived["result"]["submission"]
            generate.return_value = ["delete the file"]
            rejected = send_agent_request(
                path, "agent.prepare_plan", {"instruction": "Remove the old file"}, timeout=2
            )
            assert rejected["error"]["code"] == "unsupported_plan"
            execute.assert_not_called()
            repeated = {
                **submission,
                "steps": [
                    *submission["steps"],
                    {"instruction": "go to workspace 3", "expect": {"workspace": 3}},
                ],
            }
            rejected = send_agent_request(path, "agent.submit", repeated, timeout=2)
            assert rejected["error"]["code"] == "invalid_request"
            assert "repeats a step" in rejected["error"]["message"]
            execute.assert_not_called()
            result = send_agent_request(path, "agent.do", submission, timeout=2)
            assert result["ok"] is True and result["result"]["ok"] is True
            assert [call.args[1] for call in execute.call_args_list] == [
                "launch firefox on workspace 2",
                "switch to workspace 3",
            ]
            assert [len(call.kwargs["checkpoints"]) for call in execute.call_args_list] == [2, 1]
            assert [call.kwargs["expects"] for call in execute.call_args_list] == [
                None,
                (Workspace(3),),
            ]
        finally:
            service.stop_serving()


def test_prepare_plan_expands_before_review_and_rejects_invalid_continuations(
    tmp_path: Path,
) -> None:
    path = tmp_path / "agent.sock"
    service = AgentService(
        agent_socket=path,
        daemon_socket=tmp_path / "absent",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    first = [f"switch to workspace {i}" for i in range(1, 9)]
    tail = [f"switch to workspace {i}" for i in range(9, 13)]
    generate = AsyncMock(return_value=first)
    continuation = AsyncMock(return_value=tail)

    def run(req_id, instruction, **kwargs):
        return TaskOutcome(
            {"id": req_id, "ok": True, "result": {"ok": True}}, True, executed_actions=1
        )

    with (
        patch.object(service._router, "planning_apps", return_value=set()),
        patch.object(
            service,
            "_make_vlm_client",
            return_value=Mock(
                generate_task_steps=generate,
                continue_task_steps=continuation,
                generate_task_completion=AsyncMock(return_value={"workspace": 8}),
            ),
        ),
        patch.object(service, "_run_do_task", side_effect=run) as execute,
    ):
        service.start()
        try:
            payload = {
                "instruction": "Tour the first twelve workspaces",
                "expect": {"workspace": 12},
            }
            preview = send_agent_request(path, "agent.prepare_plan", payload, timeout=2)
            assert preview["ok"] and preview["result"]["requires_review"]
            assert preview["result"]["model_calls"] == 2
            assert continuation.call_args.args[2] == first
            submission = preview["result"]["submission"]
            assert [step["instruction"] for step in submission["steps"]] == first + tail
            execute.assert_not_called()

            for invalid in (
                [],
                ["go to workspace 1"],
                tail + ["switch to workspace 13"],
                None,
                ["delete a file"],
            ):
                continuation.return_value = invalid
                rejected = send_agent_request(path, "agent.prepare_plan", payload, timeout=2)
                assert rejected["error"]["code"] == "unsupported_plan"
            continuation.return_value = []
            complete = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "Tour the first eight workspaces", "derive_expect": True},
                timeout=2,
            )
            assert complete["ok"] and len(complete["result"]["submission"]["steps"]) == 8
            assert complete["result"]["model_calls"] == 3
            assert complete["result"]["submission"]["expect"] == {"workspace": 8}
            execute.assert_not_called()
            generate.reset_mock()
            explicit = send_agent_request(
                path, "agent.prepare_plan", {"instruction": "; then ".join(first + tail)}, timeout=2
            )
            assert explicit["ok"] and explicit["result"]["model_calls"] == 0
            overlong = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "; then ".join(first + tail + ["switch to workspace 13"])},
                timeout=2,
            )
            assert overlong["error"]["code"] == "unsupported_plan"
            generate.assert_not_called()
            result = send_agent_request(path, "agent.do", submission, timeout=2)
            assert result["ok"] and result["result"]["ok"]
            assert [call.args[1] for call in execute.call_args_list] == first + tail
            assert [call.kwargs["max_steps"] for call in execute.call_args_list] == list(
                range(12, 0, -1)
            )
            assert execute.call_args.kwargs["expects"] == (Workspace(12),)
        finally:
            service.stop_serving()


def test_prepare_plan_prioritizes_mentioned_app_over_128_limit(tmp_path: Path) -> None:
    path = tmp_path / "agent.sock"
    service = AgentService(
        agent_socket=path,
        daemon_socket=tmp_path / "absent",
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
    )
    apps = {f"app-{index:03d}" for index in range(140)} | {"zed"}
    generate = AsyncMock(return_value=["launch zed on workspace 2"])
    with (
        patch.object(service._router, "planning_apps", return_value=apps),
        patch.object(
            service,
            "_make_vlm_client",
            return_value=Mock(generate_task_steps=generate),
        ),
    ):
        service.start()
        try:
            preview = send_agent_request(
                path,
                "agent.prepare_plan",
                {"instruction": "Put zed on two"},
                timeout=2,
            )
            assert preview["ok"] is True
            sent_apps = generate.call_args.args[1]
            assert len(sent_apps) == 128
            assert "zed" in sent_apps
        finally:
            service.stop_serving()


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


def test_session_error_classification_and_background_without_proactive(tmp_path: Path):
    audit = AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal")
    service = AgentService(
        agent_socket=tmp_path / "agent.sock",
        daemon_socket=tmp_path / "daemon.sock",
        audit=audit,
    )
    assert (
        service._classify_daemon_error(RuntimeError("session_exists: a session is already active"))
        == "session_exists"
    )
    assert service._classify_daemon_error(RuntimeError("rebind_required")) == "rebind_required"
    assert (
        service._classify_daemon_error(RuntimeError("authorization_required"))
        == "authorization_required"
    )
    assert service._classify_daemon_error(RuntimeError("socket refused")) == "daemon_unavailable"

    service._session = object()  # type: ignore[assignment]
    service._session_id = "sess_stale"
    service._close_daemon_locked(end_session=False)
    assert service._session is None
    assert service._session_id is None

    service.start()
    try:
        denied = service.dispatch(
            "bg-1", "agent.background", {"operation": "system_resources", "notify": True}
        )
        assert denied["ok"] is False
        assert denied["error"]["code"] == "proactive_unavailable"
        allowed = service.dispatch(
            "bg-2", "agent.background", {"operation": "system_resources", "notify": False}
        )
        assert allowed["ok"] is True
        assert allowed["result"]["execution_class"] == "background_read_only"
    finally:
        service.stop_serving()
