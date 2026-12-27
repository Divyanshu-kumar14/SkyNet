from __future__ import annotations

import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.runtime import (
    AgentSupervisor,
    EventType,
    TaskExecutionContext,
    TaskOutcome,
    TaskQueueFullError,
)
from skynet_agent.runtime.background import BackgroundRequest, run_background
from skynet_agent.service import AgentService


def _log(text: str, *, high: bool = False) -> dict[str, str]:
    return {"operation": "log_analyze", "text": text, "priority": "high" if high else "normal"}


def test_lanes_wait_cancel_and_fence_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = {name: threading.Event() for name in ("one", "two", "three", "desktop", "model")}
    release = {name: threading.Event() for name in ("one", "two", "desktop", "model")}
    fenced: list[int] = []

    def fence(generation: int, _timeout: float) -> bool:
        fenced.append(generation)
        return True

    def background(request: BackgroundRequest, token: threading.Event) -> dict[str, Any]:
        name = str(request.argument)
        entered[name].set()
        if name in release:
            assert release[name].wait(4)
        return {"cancelled": token.is_set()}

    def desktop(ctx: TaskExecutionContext) -> TaskOutcome:
        assert ctx.is_execution_allowed()
        entered["desktop"].set()
        assert release["desktop"].wait(4)
        assert not ctx.is_execution_allowed()
        return TaskOutcome(None, False, cancelled=True)

    def model(ctx: TaskExecutionContext) -> TaskOutcome:
        assert not ctx.is_execution_allowed()
        entered["model"].set()
        assert release["model"].wait(4)
        return TaskOutcome(None, True)

    monkeypatch.setattr("skynet_agent.runtime.supervisor.run_background", background)
    sup = AgentSupervisor(on_active_cancel=fence)
    sup.start()
    try:
        one = sup.submit_background(_log("one"), correlation_id="one")
        two = sup.submit_background(_log("two"), correlation_id="two")
        desk = sup.submit(desktop)
        inference = sup.submit_model(model, correlation_id="model")
        for name in ("one", "two", "desktop", "model"):
            assert entered[name].wait(2)
        three = sup.submit_background(_log("three"), correlation_id="three")
        queued_model = sup.submit_model(
            lambda _: pytest.fail("cancelled model ran"), correlation_id="next"
        )
        assert sup.registry.get(three.task_id)["waiting_for"] == "background_worker"
        assert sup.registry.get(queued_model.task_id)["waiting_for"] == "model_inference"
        assert sup.ownership.snapshot()["holder_task_id"] == desk.task_id
        assert sup.cancel_task(queued_model.task_id).state == "cancelled"
        assert sup.cancel_task(one.task_id).state == "cancelling"
        assert not entered["three"].is_set()
        assert sup.status_snapshot()["execution_lanes"]["background_read_only"]["active"] == 2
        assert fenced == []
        release["one"].set()
        assert one.wait(2).cancelled
        assert one.outcome().value is None
        assert "result" not in sup.registry.get(one.task_id, include_result=True)
        assert three.wait(2).ok and entered["three"].is_set()
        assert not two.done and not inference.done
        assert sup.cancel_task(desk.task_id).action_fence_confirmed
        assert fenced == [desk.generation]
        release["desktop"].set()
        assert desk.wait(2).cancelled
        assert not two.done and not inference.done
        sup.emergency_stop()
        with pytest.raises(RuntimeError, match="cannot resume"):
            sup.resume_after_stop()
        with pytest.raises(RuntimeError, match="not accepting"):
            sup.submit_background(_log("new"), correlation_id="new")
        release["two"].set()
        release["model"].set()
        assert two.wait(2).cancelled and inference.wait(2).cancelled
        sup.resume_after_stop()
    finally:
        for event in release.values():
            event.set()
        assert sup.shutdown()["clean"]


def test_background_queue_limit_priority_and_starvation(monkeypatch: pytest.MonkeyPatch) -> None:
    started = {name: threading.Event() for name in ("first", "second")}
    release = {name: threading.Event() for name in started}
    order: list[str] = []

    def background(request: BackgroundRequest, _token: threading.Event) -> dict[str, Any]:
        name = str(request.argument)
        if name in started:
            started[name].set()
            assert release[name].wait(4)
        else:
            order.append(name)
        return {"sample": name}

    monkeypatch.setattr("skynet_agent.runtime.supervisor.run_background", background)
    sup = AgentSupervisor(max_queued_tasks=5)
    sup.start()
    try:
        for name in started:
            sup.submit_background(_log(name), correlation_id=name)
        assert all(event.wait(2) for event in started.values())
        normal = sup.submit_background(_log("normal"), correlation_id="normal")
        high = [
            sup.submit_background(_log(str(i), high=True), correlation_id=str(i)) for i in range(4)
        ]
        with pytest.raises(TaskQueueFullError):
            sup.submit_background(_log("overflow"), correlation_id="overflow")
        assert sup.submit(lambda _: TaskOutcome(None, True)).wait(2).ok
        assert sup.cancel_task(high[-1].task_id).state == "cancelled"
        high[-1] = sup.submit_background(
            _log("replacement", high=True), correlation_id="replacement"
        )
        release["first"].set()
        assert all(handle.wait(2).ok for handle in [normal, *high])
        assert order == ["0", "1", "2", "normal", "replacement"]
    finally:
        for event in release.values():
            event.set()
        assert sup.shutdown()["clean"]


def test_failure_and_bounded_results_do_not_leak_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    def background(request: BackgroundRequest, _token: threading.Event) -> dict[str, Any]:
        if request.argument == "failure":
            raise SystemExit("injected worker failure")
        if request.argument == "large":
            return {"data": "x" * 4097}
        return {"data": "ok"}

    monkeypatch.setattr("skynet_agent.runtime.supervisor.run_background", background)
    sup = AgentSupervisor()
    sup.start()
    try:
        for text, error in (("failure", "SystemExit"), ("large", "result_too_large")):
            handle = sup.submit_background(_log(text), correlation_id=text)
            assert handle.wait(2).error_code == error
            assert sup.registry.get(handle.task_id)["state"] == "failed"
        handle = sup.submit_background(_log("valid"), correlation_id="valid")
        assert handle.wait(2).ok
        record = sup.registry.get(handle.task_id, include_result=True)
        assert record["result"] == {"data": "ok"}
        assert record["revision"] > 2
        record["result"]["data"] = "mutated"
        assert sup.registry.get(handle.task_id, include_result=True)["result"]["data"] == "ok"
        assert sup.registry.update_phase(handle.task_id, "stale") is None
        assert sup.registry.get(handle.task_id)["revision"] == record["revision"]
        assert sup.status_snapshot()["execution_lanes"]["background_read_only"]["active"] == 0
    finally:
        assert sup.shutdown()["clean"]


def test_shutdown_reports_stalled_background_and_drops_late_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()

    def background(_request: BackgroundRequest, _token: threading.Event) -> dict[str, Any]:
        entered.set()
        assert release.wait(4)
        return {"stale": True}

    monkeypatch.setattr("skynet_agent.runtime.supervisor.run_background", background)
    sup = AgentSupervisor()
    sup.start()
    handle = sup.submit_background(_log("held"), correlation_id="held")
    try:
        assert entered.wait(2)
        report = sup.shutdown(timeout=0.05)
        assert not report["clean"] and report["unresolved_tasks"] == [handle.task_id]
        with pytest.raises(RuntimeError, match="previous supervisor"):
            sup.start()
    finally:
        release.set()
        assert handle.wait(2).cancelled
        assert not sup.registry.get(handle.task_id)["result_available"]
        assert sup.shutdown()["clean"]


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "run_shell", "command": "ls"},
        {"operation": "system_resources", "resource": "desktop"},
        {"operation": "system_resources", "execution_class": "desktop_mutation"},
        {"operation": "service_health", "port": 8080, "host": "external.invalid"},
        {"operation": "project_inspect", "directory": "/tmp/../etc"},
        {"operation": "log_analyze", "path": "/var/log/messages"},
        {"operation": "document_summarize", "text": "x" * 16_385},
    ],
)
def test_background_payload_cannot_select_other_capabilities(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        BackgroundRequest.parse(payload)


def test_read_only_operations_and_ipc_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AgentService(
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
        daemon_factory=lambda: pytest.fail("daemon acquired"),
    )
    monkeypatch.setattr(
        service.supervisor.ownership, "try_acquire", lambda *_a, **_k: pytest.fail("lease acquired")
    )
    service.supervisor.start()
    try:
        completed = threading.Event()
        with service.supervisor.bus.subscribe(
            lambda _: completed.set(), event_types=frozenset({EventType.TASK_COMPLETED})
        ):
            reply = service.dispatch("log", "agent.background", _log("ERROR fixture\nWARN fixture"))
            assert reply["ok"]
            assert completed.wait(2)
            task_id = reply["result"]["task_id"]
            result = service.dispatch("status", "agent.task_status", {"task_id": task_id})
        assert result["result"]["execution_class"] == "background_read_only"
        assert result["result"]["result"]["error_lines"] == 1
        assert result["result"]["executed_actions"] == 0
    finally:
        assert service.supervisor.shutdown()["clean"]
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("# Test project\n")
    (project / ".hidden").write_text("fixture")
    symlink = project / "link"
    symlink.symlink_to(project, target_is_directory=True)
    cancel = threading.Event()
    args = BackgroundRequest.parse({"operation": "project_inspect", "directory": str(project)})
    assert run_background(args, cancel)["entries"] == ["README.md"]
    with pytest.raises(OSError):
        run_background(
            BackgroundRequest.parse({"operation": "project_inspect", "directory": str(symlink)}),
            cancel,
        )
    summary = BackgroundRequest.parse(
        {"operation": "document_summarize", "text": "# Title\nDetails"}
    )
    assert run_background(summary, cancel)["extracts"] == ["# Title"]
    resources = BackgroundRequest.parse({"operation": "system_resources"})
    assert run_background(resources, cancel)["logical_cpus"] > 0


def test_service_health_sends_only_head_and_does_not_follow_redirect() -> None:
    received: list[bytes] = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]

        def respond() -> None:
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                request = b""
                while b"\r\n\r\n" not in request:
                    data = peer.recv(256)
                    if not data:
                        break
                    request += data
                received.append(request)
                peer.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://example.invalid\r\n\r\n")

        thread = threading.Thread(target=respond)
        thread.start()
        try:
            request = BackgroundRequest.parse({"operation": "service_health", "port": port})
            result = run_background(request, threading.Event())
        finally:
            thread.join(3)
        assert result == {"healthy": False, "http_status": 302}
        assert received == [
            f"HEAD /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
        ]


def test_started_model_ipc_discards_late_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AgentService(
        audit=AgentAudit(path=tmp_path / "audit.jsonl", journal_dir=tmp_path / "journal"),
        daemon_factory=lambda: pytest.fail("daemon acquired"),
    )
    entered, release = threading.Event(), threading.Event()

    def propose(
        req_id: str, _payload: dict[str, Any], *, ctx: TaskExecutionContext
    ) -> dict[str, Any]:
        assert not ctx.is_execution_allowed()
        entered.set()
        assert release.wait(4)
        return {"id": req_id, "ok": True, "result": {"proposal": "stale"}}

    monkeypatch.setattr(service, "_run_model_propose", propose)
    service.supervisor.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.dispatch, "proposal", "agent.propose", {})
        try:
            assert entered.wait(2)
            task = service.dispatch("list", "agent.tasks", {})["result"]["tasks"][0]
            assert task["execution_class"] == "model_inference"
            assert service.dispatch("cancel", "agent.cancel", {"task_id": task["task_id"]})["ok"]
            release.set()
            response = future.result(2)
            assert not response["ok"] and response["error"]["code"] == "model_cancelled"
            terminal = service.dispatch("status", "agent.task_status", {"task_id": task["task_id"]})
            assert terminal["result"]["state"] == "cancelled"
            assert terminal["result"]["revision"] > task["revision"]
        finally:
            release.set()
            assert service.supervisor.shutdown()["clean"]
