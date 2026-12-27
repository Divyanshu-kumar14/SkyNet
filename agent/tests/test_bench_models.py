"""Explicit budget-forwarding tests for scripts/bench-models and AgentService."""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from skynet_agent import service as service_module
from skynet_agent.audit import AgentAudit
from skynet_agent.service import AgentService
from skynet_agent.session import SessionResult
from skynet_agent.verify import FixtureState

ROOT = Path(__file__).resolve().parents[2]


def _load_bench_models() -> Any:
    path = ROOT / "scripts" / "bench-models"
    loader = importlib.machinery.SourceFileLoader("skynet_bench_models_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _make_task_yaml(path: Path, *, max_steps: int, max_seconds: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "task.yaml").write_text(
        "id: budget-probe\n"
        "name: Budget probe\n"
        "instruction: Open Compose in the fixture browser.\n"
        f"max_steps: {max_steps}\n"
        f"max_seconds: {max_seconds}\n"
        "expect:\n"
        "  fixture_state:\n"
        "    compose_open: true\n",
        encoding="utf-8",
    )
    (path / "check.py").write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("name", "max_steps", "max_seconds"),
    [
        ("t06-compose", 4, 60),
        ("t07-draft", 12, 90),
        ("t08-send-confirm", 6, 90),
        ("t09-scroll", 10, 90),
        ("t10-drag", 6, 90),
    ],
)
def test_bench_task_yaml_budgets_reach_agent_payload(
    name: str, max_steps: int, max_seconds: int
) -> None:
    bench = _load_bench_models()
    task, payload = bench.build_task_request(ROOT / "tasks" / name)
    assert task["id"] == name
    assert payload["instruction"] == task["instruction"]
    assert payload["max_steps"] == max_steps
    assert payload["max_seconds"] == max_seconds


def test_bench_budgets_flow_from_yaml_through_service_to_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_bench_models()
    task_dir = tmp_path / "suite" / "probe-task"
    _make_task_yaml(task_dir, max_steps=3, max_seconds=17)

    recorded: list[dict[str, Any]] = []

    class RecordingSession:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.state = "idle"

        def run_instruction(
            self,
            instruction: str,
            *,
            expects: tuple[Any, ...] | None = None,
            max_steps: int = 12,
            max_seconds: int = 300,
            wait_for_confirmation: bool = True,
            on_phase: Callable[[str], None] | None = None,
        ) -> SessionResult:
            recorded.append(
                {
                    "instruction": instruction,
                    "expects": expects,
                    "max_steps": max_steps,
                    "max_seconds": max_seconds,
                    "wait_for_confirmation": wait_for_confirmation,
                    "on_phase": on_phase,
                }
            )
            return SessionResult(ok=True, state="idle", details={"approvals": 0})

    monkeypatch.setattr(service_module, "AgentSession", RecordingSession)

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    agent_sock = runtime_dir / "agent.sock"
    audit = AgentAudit(
        path=tmp_path / "audit.jsonl",
        journal_dir=tmp_path / "journal",
    )
    service = AgentService(
        agent_socket=agent_sock,
        daemon_factory=lambda: (object(), "sess-budget-probe"),
        audit=audit,
    )
    service.start()
    try:
        report = bench.run_suite(
            SimpleNamespace(
                consent=True,
                agent_socket=str(agent_sock),
                state_dir=str(tmp_path / "state"),
                runs=2,
                suite=str(task_dir),
                locked=False,
                timeout=5.0,
                audit=None,
            )
        )
    finally:
        service.stop_serving()

    assert report["status"] == "measured"
    assert report["tasks"]["probe-task"]["successes"] == 2
    assert len(recorded) == 2
    for call in recorded:
        assert call["instruction"] == "Open Compose in the fixture browser."
        assert call["max_steps"] == 3
        assert call["max_seconds"] == 17
        assert call["expects"] == (FixtureState({"compose_open": True}),)
        assert call["wait_for_confirmation"] is True
        assert callable(call["on_phase"])


def test_bench_grounding_image_max_tokens_override_is_bounded() -> None:
    from skynet_agent.models.base import MAX_IMAGE_TOKENS

    bench = _load_bench_models()
    manifest = SimpleNamespace(image_max_tokens=1280)
    assert bench._resolve_image_max_tokens(manifest, None) == 1280
    assert bench._resolve_image_max_tokens(manifest, 640) == 640
    for invalid in (0, -1, MAX_IMAGE_TOKENS + 1):
        with pytest.raises(SystemExit, match="--image-max-tokens must be between"):
            bench._resolve_image_max_tokens(manifest, invalid)


def test_bench_grounding_passes_image_max_tokens_override_to_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    import skynet_agent.models.llama as llama_module

    bench = _load_bench_models()
    image = tmp_path / "screen.png"
    Image.new("RGB", (200, 120), (10, 20, 30)).save(image)
    labels = {
        "version": 1,
        "consent": True,
        "screens": [
            {
                "id": "screen-1",
                "image": image.name,
                "width": 200,
                "height": 120,
                "consent": True,
                "targets": [
                    {
                        "id": "target-1",
                        "category": "text",
                        "label": "Sign in",
                        "box": [40, 30, 40, 20],
                    }
                ],
            }
        ],
    }
    captured: list[dict[str, Any]] = []

    class FakeVLMClient:
        def __init__(self, socket_path: Path, **kwargs: Any) -> None:
            captured.append({"socket_path": socket_path, **kwargs})

        async def propose(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(x=0.5, y=0.5)

    monkeypatch.setattr(llama_module, "VLMClient", FakeVLMClient)
    report = asyncio.run(
        bench._run_grounding_async(
            labels=labels,
            labels_dir=tmp_path,
            model_socket=tmp_path / "model.sock",
            model_id="jedi-3b-1080p",
            image_max_tokens=512,
        )
    )

    assert report["image_max_tokens"] == 512
    assert len(captured) == 1
    assert captured[0]["socket_path"] == tmp_path / "model.sock"
    assert captured[0]["image_max_tokens"] == 512
    assert captured[0]["max_output_tokens"] == 120
    assert captured[0]["prompt_convention"] == "jedi-3b-1080p"
    assert len(report["predictions"]) == 3
    assert all(entry["valid"] for entry in report["predictions"])
