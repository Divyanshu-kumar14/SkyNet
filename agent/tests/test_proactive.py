from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from skynet_agent.audit import AgentAudit
from skynet_agent.cli import main
from skynet_agent.runtime import proactive as runtime
from skynet_agent.runtime import proactive_sources as sources
from skynet_agent.service import AgentService, send_agent_request


def write_profile(path: Path, **fields: Any) -> None:
    path.write_text(json.dumps({"enabled": True, **fields}))


def eventually(read: Callable[[], Any], timeout: float = 2) -> Any:
    deadline = time.monotonic() + timeout
    while not (result := read()):
        assert time.monotonic() < deadline, "proactive condition did not arrive"
        time.sleep(0.01)
    return result


def test_proactive_demonstrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence_path = os.getenv("SKYNET_PHASE29_EVIDENCE")
    if not evidence_path:
        monkeypatch.setattr(runtime, "POLL_S", 0.06)
    profile = tmp_path / "proactive.json"
    socket_path = tmp_path / "agent.sock"
    log = tmp_path / "dev.log"
    log.write_text("INFO started\nERROR fixture content stays local\n")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    units: list[bool] = []
    memory_samples: list[float] = []
    failed = False
    free = 0.5
    attempts: Counter[str] = Counter()

    def services(names: tuple[str, ...]) -> dict[str, bool]:
        assert names == ("dev.service",)
        units.append(failed)
        return {"dev.service": failed}

    def memory() -> float:
        memory_samples.append(free)
        return free

    def inspect(path: Path) -> dict[str, int]:
        attempts["log_reads"] += 1
        return real_inspect(path)

    def notification(_: str) -> bool:
        attempts["desktop_pushes"] += 1
        return True

    def unexpected(kind: str) -> Any:
        attempts[kind] += 1
        pytest.fail(f"unexpected proactive {kind}")

    real_inspect = sources.inspect_log
    monkeypatch.setattr(sources, "failed_units", services)
    monkeypatch.setattr(sources, "available_memory", memory)
    monkeypatch.setattr(sources, "focused_app", lambda: "unrelated-editor")
    monkeypatch.setattr(sources, "inspect_log", inspect)
    monkeypatch.setattr(sources, "notify_desktop", notification)
    service = AgentService(
        agent_socket=socket_path,
        proactive_config=profile,
        audit=AgentAudit(path=tmp_path / "audit", journal_dir=tmp_path / "journal"),
        daemon_factory=lambda: unexpected("desktop_control"),
    )
    monkeypatch.setattr(service, "_make_vlm_client", lambda **_: unexpected("model_invocations"))

    def request(operation: str, **fields: Any) -> dict[str, Any]:
        return send_agent_request(
            socket_path,
            "agent.proactive",
            {"operation": operation, **fields},
        )

    def inbox() -> list[dict[str, Any]]:
        return request("inbox")["result"]["notices"]

    def wait_notice(kind: str) -> dict[str, Any]:
        return eventually(
            lambda: next((notice for notice in inbox() if notice["kind"] == kind), None),
            timeout=runtime.POLL_S * 2 + 2,
        )

    def background(notify: bool) -> dict[str, Any]:
        return send_agent_request(
            socket_path,
            "agent.background",
            {
                "operation": "log_analyze",
                "text": "INFO fixture",
                "notify": notify,
            },
        )

    idle: dict[str, Any] = {}

    def measure_idle(label: str) -> None:
        wall_start, cpu_start = time.monotonic(), time.process_time()
        rss_before = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf(
            "SC_PAGE_SIZE"
        )
        time.sleep(10)
        idle[label] = {
            "wall_seconds": round(time.monotonic() - wall_start, 3),
            "agent_process_cpu_ms": round((time.process_time() - cpu_start) * 1000, 3),
            "agent_process_rss_bytes_before": rss_before,
            "agent_process_rss_bytes_after": (
                int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
            ),
            "proactive_threads": sum(t.name == "skynet-proactive" for t in threading.enumerate()),
        }

    service.start()
    try:
        assert request("inbox")["result"]["enabled"] is False
        assert not background(True)["ok"]
        assert not request("event", app="unknown", kind="changed", event_id="one")["ok"]
        assert not inbox() and not units and not memory_samples
        if evidence_path:
            measure_idle("disabled")

        write_profile(
            profile,
            desktop=True,
            tasks="suggest",
            resource_pressure="suggest",
            services={"dev.service": {"permission": "approve", "log": str(log)}},
        )
        assert request("reload")["ok"]
        eventually(lambda: memory_samples, timeout=runtime.POLL_S + 2)
        if evidence_path:
            measure_idle("enabled_healthy_fixtures")
        assert not inbox()

        unmonitored = background(False)["result"]["task_id"]
        eventually(
            lambda: (service.supervisor.registry.get(unmonitored) or {}).get("state") == "completed"
        )
        assert not inbox()

        free = 0.08
        eventually(lambda: memory_samples[-1] == 0.08, timeout=runtime.POLL_S + 2)
        assert not inbox()
        free = 0.5
        eventually(lambda: memory_samples[-1] == 0.5, timeout=runtime.POLL_S + 2)
        assert not inbox()

        start = time.monotonic()
        failed = True
        failure = wait_notice("service_failure")
        service_ms = (time.monotonic() - start) * 1000
        assert failure["priority"] == "high" and failure["capability"] == "inspect_log"
        assert attempts["log_reads"] == 0
        assert not request("inspect", id="0" * 32)["ok"]
        assert attempts["log_reads"] == 0
        assert (
            main(["proactive", "--agent-socket", str(socket_path), "inspect", failure["id"]]) == 0
        )
        summary = json.loads(capsys.readouterr().out)["log_summary"]
        assert summary == {"bytes_scanned": log.stat().st_size, "error_lines": 1}
        assert not request("inspect", id=failure["id"])["ok"]
        assert attempts["log_reads"] == 1

        start = time.monotonic()
        assert (
            main(
                [
                    "background",
                    "system_resources",
                    "--notify",
                    "--json",
                    "--agent-socket",
                    str(socket_path),
                ]
            )
            == 0
        )
        task_id = json.loads(capsys.readouterr().out)["result"]["task_id"]
        completion = wait_notice("task_completed")
        task_ms = (time.monotonic() - start) * 1000
        assert completion["source"] == task_id and completion["delivery"] == "inbox"
        assert not request("inspect", id=completion["id"])["ok"]

        start = time.monotonic()
        free = 0.05
        pressure = wait_notice("resource_pressure")
        resource_ms = (time.monotonic() - start) * 1000
        assert pressure["priority"] == "normal" and pressure["capability"] is None
        assert "pausing builds" in pressure["message"]
        assert not request("inspect", id=pressure["id"])["ok"]
        result = request("inbox")["result"]
        counts = Counter(item["kind"] for item in result["notices"])
        assert counts == {"service_failure": 1, "task_completed": 1, "resource_pressure": 1}
        assert all(item["delivery"] == "inbox" for item in result["notices"])
        assert len(units) >= 3 and units[-2:] == [True, True]
        assert attempts == {"log_reads": 1}
        for ident in (unmonitored, task_id):
            task = service.supervisor.registry.get(ident)
            assert task and task["executed_actions"] == task["model_calls"] == 0

        if evidence_path:
            Path(evidence_path).write_text(
                json.dumps(
                    {
                        "method": (
                            "live AgentService and same-UID CLI/IPC with injected source values"
                        ),
                        "service_and_memory_poll_interval_seconds": runtime.POLL_S,
                        "positive_labels_detected": dict(counts),
                        "negative_episodes": {
                            "disabled_and_unregistered": 0,
                            "healthy_service_and_memory": 0,
                            "unmonitored_task_completed": 0,
                            "single_low_memory_sample": 0,
                        },
                        "suggestion_precision": 3 / sum(counts.values()),
                        "false_positive_rate": 0 / 4,
                        "duplicate_notification_rate": (sum(counts.values()) - len(counts)) / 3,
                        "desktop_interruptions": attempts["desktop_pushes"],
                        "detection_latency_ms": {
                            "service_state_change_to_inbox": round(service_ms, 3),
                            "task_submission_to_inbox_upper_bound": round(task_ms, 3),
                            "sustained_memory_pressure_to_inbox": round(resource_ms, 3),
                        },
                        "additional_model_invocations": attempts["model_invocations"],
                        "idle_resource_consumption": idle,
                        "unauthorized_action_count": attempts["desktop_control"]
                        + attempts["log_reads"]
                        - 1,
                        "explicitly_approved_log_reads": attempts["log_reads"],
                        "operations_denied": [
                            "unknown_app",
                            "unregistered_task_monitoring",
                            "forged_notice",
                            "replay",
                            "task_inspection",
                            "pressure_inspection",
                        ],
                        "notices": result["notices"],
                        "runtime_counters": result["metrics"],
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
    finally:
        service.stop_serving()


def test_application_events_reminders_dismissal_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile, feedback = tmp_path / "profile.json", tmp_path / "feedback.json"
    write_profile(
        profile,
        quiet=True,
        exclude_apps=["Excluded"],
        apps={
            "editor": {"error": "suggest", "changed": "suggest"},
            "observer": {"changed": "observe"},
            "excluded": {"changed": "suggest"},
        },
        reminders={"review": {"at": int(time.time()) + 2, "permission": "suggest"}},
    )
    worker = runtime.Proactive(profile, feedback, paused=lambda: False, busy=lambda: True)

    def inbox() -> dict[str, Any]:
        return worker.request({"operation": "inbox"})

    def send(app: str, kind: str, event_id: str) -> None:
        worker.request({"operation": "event", "app": app, "kind": kind, "event_id": event_id})

    worker.start()
    try:
        with pytest.raises(ValueError, match="not authorized"):
            send("excluded", "changed", "1")
        with pytest.raises(ValueError, match="invalid"):
            send("editor", "changed", "arbitrary instruction with spaces")
        for _ in range(3):
            send("editor", "error", "1")
        send("observer", "changed", "1")
        eventually(lambda: inbox()["metrics"].get("observed_only"))
        assert not any(n["kind"] == "app_error" for n in inbox()["notices"])
        send("editor", "error", "2")
        send("editor", "error", "3")
        send("editor", "changed", "1")
        kinds = {"app_error", "app_changed", "reminder"}
        eventually(lambda: {n["kind"] for n in inbox()["notices"]} == kinds, timeout=3)
        changed = next(n for n in inbox()["notices"] if n["kind"] == "app_changed")
        worker.request({"operation": "dismiss", "id": changed["id"]})
        assert feedback.stat().st_mode & 0o777 == 0o600
        assert "editor" not in feedback.read_text()
        assert inbox()["metrics"]["duplicate_events"] == 2

        worker.close()
        worker.start()
        send("editor", "changed", "fresh")
        eventually(lambda: inbox()["metrics"].get("dismissed_suppressed"))
        assert not inbox()["notices"]
        profile.write_text('{"enabled":true,"tasks":"preauthorized"}')
        with pytest.raises(ValueError, match="disabled"):
            worker.reload()
        assert not inbox()["enabled"]
    finally:
        worker.close()


def test_preauthorized_scope_quiet_popup_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile, feedback = tmp_path / "profile.json", tmp_path / "feedback.json"
    log = tmp_path / "dev.log"
    log.write_text("ERROR error\n")
    link = tmp_path / "link.log"
    link.symlink_to(log)
    with pytest.raises(ValueError, match="regular"):
        sources.inspect_log(link)

    popups: list[str] = []
    monkeypatch.setattr(sources, "failed_units", lambda units: dict.fromkeys(units, True))
    monkeypatch.setattr(sources, "focused_app", lambda: "")
    monkeypatch.setattr(sources, "notify_desktop", lambda msg: popups.append(msg) is None)
    worker = runtime.Proactive(profile, feedback, paused=lambda: False, busy=lambda: False)

    def inbox() -> dict[str, Any]:
        return worker.request({"operation": "inbox"})

    def configure(quiet: bool, unit: str, **fields: Any) -> None:
        write_profile(
            profile,
            quiet=quiet,
            desktop=True,
            tasks="suggest",
            services={unit: fields},
        )

    configure(True, "auto.service", permission="preauthorized", log=str(log))
    worker.start()
    try:
        eventually(lambda: inbox()["metrics"].get("preauthorized_inspections"))
        assert inbox()["notices"][0]["log_summary"] == {"bytes_scanned": 12, "error_lines": 1}
        assert not popups
        configure(False, "popup.service", permission="suggest")
        worker.reload()
        eventually(lambda: inbox()["metrics"].get("desktop_notices"))
        assert len(popups) == 1
        assert "popup.service" in popups[0]

        for i in range(6):
            worker.task_completed(worker.profile, str(i))
        eventually(lambda: inbox()["metrics"].get("rate_limited") == 3)
        assert inbox()["metrics"]["inbox_notices"] == 5
    finally:
        worker.close()


def test_systemd_adapter_uses_exact_units_and_fixed_local_bus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/123")
    commands = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        assert kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/123/bus"
        assert kwargs["timeout"] == 1
        return subprocess.CompletedProcess(
            command,
            1,
            (
                b"Id=one.service\nActiveState=failed\n\n"
                b"Id=two.service\nActiveState=inactive\n\nId=unknown.service\nActiveState=failed\n"
            ),
        )

    monkeypatch.setattr(sources.subprocess, "run", run)
    assert sources.failed_units(("one.service", "two.service")) == {
        "one.service": True,
        "two.service": False,
    }
    assert commands == [
        [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--property=Id,ActiveState",
            "--",
            "one.service",
            "two.service",
        ]
    ]
