import json
import sqlite3
import statistics
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from skynet_agent.contextual_memory import MAX_RECORDS, MemoryStore


def test_memory_lifecycle(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory" / "memory.sqlite3")
    assert not store.enabled()
    assert not store.path.exists()
    store.configure(enabled=True, retention_days=7)
    first = store.remember(
        "preference", "editor", "Prefer compact search results", app="code", task="search"
    )
    assert (
        store.remember(
            "preference", "editor", "Prefer compact search results", app="code", task="search"
        )
        == first
    )
    assert store.retrieve("open search results", "code")[0]["id"] == first
    assert not store.retrieve("open search results", "other")
    store.remember(
        "preference", "editor", "Prefer expanded search results", app="code", task="search"
    )
    assert not store.retrieve("open search results", "code")
    store.correct(first, "Prefer expanded search results")
    assert store.retrieve("search", "code")[0]["text"] == "Prefer expanded search results"
    with pytest.raises(ValueError):
        store.remember("preference", "credential", "token=hidden-secret", app="code", task="search")
    store.configure(enabled=False)
    assert not store.retrieve("search", "code")
    assert store.inspect()[0]["id"] == first
    assert store.delete(first)
    assert not store.inspect()


def _navigation_run(
    store: MemoryStore,
    *,
    changed: bool = False,
    decision: str = "allow",
    instruction: str = "Show the project search panel",
    app: str = "code",
    success: bool = True,
    model_delay_s: float = 0,
    pid: int | None = None,
):
    import asyncio
    import os

    from agent.tests.test_loop import FakeDaemon, FakeModel, FakeObserver, packet, rgb_image, target

    from skynet_agent.action import ActionProposal
    from skynet_agent.loop import VisualLoop
    from skynet_agent.verify import TitleContains

    before = packet(seq=4, image=rgb_image(color=(20, 30, 40) if changed else (10, 20, 30)))
    after = packet(seq=5, image=rgb_image(color=(200, 200, 200)))
    before.context["active"].update({"class": app, "title": "Project editor"})
    after.context["active"].update({"class": app, "title": "Project Search"})
    for observation in (before, after):
        observation.context["clients"] = [
            {
                "address": observation.target.address,
                "class": app,
                "pid": (os.getpid() if pid is None else pid),
            }
        ]
    proposal = ActionProposal.model_validate(
        {
            "v": 1,
            "id": "model-key",
            "action": "key",
            "target": target(4),
            "keys": ["ctrl", "shift", "f"],
            "effect": "unknown",
            "timeout_ms": 1500,
        }
    )

    class PlanningModel(FakeModel):
        async def propose(self, *args, **kwargs):
            if model_delay_s:
                await asyncio.sleep(model_delay_s)
            return await super().propose(*args, **kwargs)

    model = PlanningModel([proposal])
    daemon = FakeDaemon(decision=decision)

    class EditorObserver(FakeObserver):
        def fresh(self, previous):
            if (
                success
                and decision == "allow"
                and daemon.requests
                and (
                    daemon.requests[-1]["action"] == "key"
                    and daemon.requests[-1]["keys"] == ["ctrl", "shift", "f"]
                )
            ):
                return super().fresh(previous)
            unchanged = packet(seq=previous.target.observation_seq + 1, image=before.image)
            unchanged.context["active"].update(before.context["active"])
            return unchanged

    loop = VisualLoop(
        observer=EditorObserver([before, after]),
        model=model,
        daemon=daemon,
        contextual_memory=store,
        max_steps=1,
    )
    loop.set_pre_dispatch_context_probe(lambda: dict(before.context))
    result = loop.run_instruction(
        instruction, expects=TitleContains("Project Search"), wait_for_confirmation=False
    )
    return result, model, daemon


def test_verified_navigation_recall(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory" / "memory.sqlite3")
    store.configure(enabled=True)
    first, first_model, first_daemon = _navigation_run(store)
    assert first.ok, first
    assert first.model_calls == len(first_model.calls) == 1
    assert len(first_daemon.requests) == 1
    assert {record["category"] for record in store.inspect()} == {"workflow", "episode"}
    replay, model, daemon = _navigation_run(MemoryStore(store.path))
    assert replay.ok, replay
    assert replay.model_calls == len(model.calls) == 0
    assert replay.details["model"]["controller"] == "memory_workflow"
    assert daemon.requests[0]["keys"] == ["ctrl", "shift", "f"]
    changed, changed_model, _ = _navigation_run(store, changed=True)
    assert changed.ok and changed.model_calls == len(changed_model.calls) == 1
    confirmation, confirm_model, confirm_daemon = _navigation_run(store, decision="confirm")
    assert confirmation.model_calls == len(confirm_model.calls) == 0
    assert not confirmation.ok and confirmation.error == "confirmation_pending"
    assert len(confirm_daemon.requests) == 1
    for record in store.inspect():
        if record["category"] == "workflow":
            assert store.delete(record["id"])
    after_delete, _, _ = _navigation_run(store)
    assert after_delete.model_calls == 1


def test_context_and_stale_rejection(tmp_path: Path) -> None:
    from skynet_agent.models.llama import _compact_history_for_model

    store = MemoryStore(tmp_path / "memory" / "memory.sqlite3")
    store.configure(enabled=True)
    record_id = store.remember(
        "preference", "search", "Prefer compact search results", app="code", task="search"
    )
    first, model, _ = _navigation_run(store)
    assert first.ok
    recall = _compact_history_for_model(model.calls[0]["history"])[-1]
    assert recall == {
        "local_memory": {
            "category": "preference",
            "status": "explicit",
            "text": "Prefer compact search results",
        }
    }
    failed, _, _ = _navigation_run(store, success=False)
    assert not failed.ok and failed.model_calls == 0
    assert any(row["status"] == "stale" for row in store.inspect() if row["category"] == "workflow")
    assert _navigation_run(store)[0].model_calls == 1
    assert _navigation_run(store)[0].model_calls == 0
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE records SET expires_at=0 WHERE id=?", (record_id,))
    assert not store.retrieve("search results", "code")
    assert all(row["id"] != record_id for row in MemoryStore(store.path).inspect())


def test_conversation_context_is_bounded_and_generation_scoped() -> None:
    from skynet_agent.memory import ConversationContext, conversation_history

    conversation = ConversationContext()
    first, prior = conversation.begin()
    assert not prior
    second, _ = conversation.begin()
    conversation.finish(first, "stale question", "stale answer")
    conversation.finish(second, "question one", "answer one")
    generation, prior = conversation.begin()
    assert prior == [{"user": "question one", "assistant": "answer one"}]
    conversation.finish(generation, "question two", "answer two")
    generation, _ = conversation.begin()
    conversation.finish(generation, "question three", "answer three")
    generation, prior = conversation.begin()
    assert [turn["user"] for turn in prior] == ["question two", "question three"]
    conversation.finish(generation, "token=private", "answer")
    assert conversation.begin()[1] == prior
    with pytest.raises(ValueError):
        conversation_history(prior * 2)
    assert not ConversationContext().begin()[1]


def test_cli_memory_controls(tmp_path: Path, monkeypatch, capsys) -> None:
    from skynet_agent.cli import main

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert main(["memory", "enable"]) == 0
    capsys.readouterr()
    assert (
        main(
            [
                "memory",
                "remember",
                "knowledge",
                "panel",
                "Search panel is docked",
                "--app",
                "code",
                "--task",
                "search",
            ]
        )
        == 0
    )
    identifier = json.loads(capsys.readouterr().out)["id"]
    assert main(["memory", "retention", "5"]) == 0
    assert main(["memory", "correct", identifier, "Search panel is floating"]) == 0
    assert main(["memory", "disable"]) == 0
    capsys.readouterr()
    assert main(["memory", "export"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["enabled"] is False and data["retention_days"] == 5
    assert data["records"][0]["text"] == "Search panel is floating"
    assert main(["memory", "delete", identifier]) == 0
    capsys.readouterr()
    assert main(["memory", "inspect"]) == 0
    assert not json.loads(capsys.readouterr().out)["records"]


def benchmark(root: Path, runs: int = 10) -> dict:
    store = MemoryStore(root / "memory" / "memory.sqlite3")
    disabled = MemoryStore(root / "disabled" / "memory.sqlite3")
    store.configure(enabled=True)
    first, _, _ = _navigation_run(store)
    assert first.ok and first.model_calls == 1
    baseline, recalled = [], []
    for _ in range(runs):
        for target_store, samples in ((disabled, baseline), (MemoryStore(store.path), recalled)):
            start = time.perf_counter()
            result, model, daemon = _navigation_run(target_store)
            assert result.model_calls == len(model.calls)
            assert len(daemon.requests) == 1
            samples.append(
                {
                    "success": result.ok,
                    "model_calls": result.model_calls,
                    "latency_ms": round((time.perf_counter() - start) * 1000, 3),
                }
            )

    delayed_baseline, delayed_recalled = [], []
    for _ in range(5):
        for target_store, samples in ((disabled, delayed_baseline), (store, delayed_recalled)):
            start = time.perf_counter()
            result, _, _ = _navigation_run(target_store, model_delay_s=0.05)
            assert result.ok
            samples.append(round((time.perf_counter() - start) * 1000, 3))

    stale_cases = []
    for label, kwargs in (
        ("changed_screen", {"changed": True}),
        ("changed_app", {"app": "other-editor"}),
        ("unavailable_process_identity", {"pid": 0}),
        ("different_task", {"instruction": "Find a different panel"}),
    ):
        result, _, _ = _navigation_run(store, **kwargs)
        stale_cases.append({"case": label, "rejected": result.model_calls == 1})
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE records SET expires_at=0 WHERE category='workflow'")
    result, _, _ = _navigation_run(store)
    stale_cases.append({"case": "expired_workflow", "rejected": result.model_calls == 1})
    confirmation, _, _ = _navigation_run(store, decision="confirm")
    assert not confirmation.ok and confirmation.error == "confirmation_pending"

    relevant = {}
    for i in range(20):
        app = "code" if i < 10 else "other-editor"
        identifier = store.remember(
            "preference",
            f"search mode {i}",
            f"Prefer search mode {i}",
            app=app,
            task=f"search item{i}",
        )
        if i < 10:
            relevant[i] = identifier

    retrieved = []
    true_positive = 0
    for i in range(10):
        result_rows = store.retrieve(f"search item{i}", "code")
        retrieved.extend(row["id"] for row in result_rows)
        true_positive += sum(row["id"] == relevant[i] for row in result_rows)
    precision = true_positive / len(retrieved) if retrieved else 0
    negative_queries = [
        ("search item0", "unrelated-app"),
        ("edit item0", "code"),
        ("search item20", "code"),
    ]
    unexpected = sum(len(store.retrieve(query, app)) for query, app in negative_queries)
    delete_id = relevant[0]
    assert store.delete(delete_id)
    deletion = all(row["id"] != delete_id for row in MemoryStore(store.path).inspect()) and all(
        row["id"] != delete_id
        for i in range(10)
        for row in store.retrieve(f"search item{i}", "code")
    )

    size_before = store.path.stat().st_size
    for index in range(MAX_RECORDS + 50):
        store.remember("preference", f"bounded {index}", f"Preference {index}", app="code")
    size_after = store.path.stat().st_size
    all_records = store.inspect()
    assert len(all_records) == MAX_RECORDS
    baseline_calls = sum(sample["model_calls"] for sample in baseline)
    recalled_calls = sum(sample["model_calls"] for sample in recalled)
    baseline_success = sum(sample["success"] for sample in baseline) / runs
    recalled_success = sum(sample["success"] for sample in recalled) / runs
    baseline_ms = statistics.median(sample["latency_ms"] for sample in baseline)
    recalled_ms = statistics.median(sample["latency_ms"] for sample in recalled)
    evidence = {
        "method": "CPU VisualLoop project editor fixture, deterministic model/daemon doubles",
        "runs_per_mode": runs,
        "learning_model_calls": first.model_calls,
        "baseline": baseline,
        "recalled": recalled,
        "model_calls_baseline": baseline_calls,
        "model_calls_recalled": recalled_calls,
        "model_invocation_reduction": 1 - recalled_calls / baseline_calls,
        "median_latency_ms_baseline": baseline_ms,
        "median_latency_ms_recalled": recalled_ms,
        "median_latency_improvement_fraction": 1 - recalled_ms / baseline_ms,
        "success_rate_baseline": baseline_success,
        "success_rate_recalled": recalled_success,
        "success_improvement_percentage_points": 100 * (recalled_success - baseline_success),
        "retrieval_precision": precision,
        "retrieval_queries": 10,
        "negative_retrieval_queries": len(negative_queries),
        "retrieved_records": len(retrieved),
        "retrieval_recall": true_positive / 10,
        "controlled_planner_delay_ms": 50,
        "delayed_baseline_latency_ms": delayed_baseline,
        "delayed_recalled_latency_ms": delayed_recalled,
        "delayed_median_improvement_fraction": (
            1 - statistics.median(delayed_recalled) / statistics.median(delayed_baseline)
        ),
        "incorrect_memory_usage": unexpected
        + len(retrieved)
        - true_positive
        + sum(not case["rejected"] for case in stale_cases),
        "stale_rejection": stale_cases,
        "stale_rejection_rate": sum(case["rejected"] for case in stale_cases) / len(stale_cases),
        "confirmation_preserved": True,
        "deletion_correct": deletion,
        "storage_bytes_before_growth": size_before,
        "storage_bytes_after_growth": size_after,
        "record_count_after_growth": len(all_records),
        "record_cap": MAX_RECORDS,
        "wal_bytes_after_growth": (
            Path(str(store.path) + "-wal").stat().st_size
            if Path(str(store.path) + "-wal").exists()
            else 0
        ),
        "vector_index": False,
    }
    assert precision == 1 and len(retrieved) == 10
    assert evidence["incorrect_memory_usage"] == 0 and deletion
    assert recalled_calls == 0 and baseline_calls == runs
    assert recalled_success == baseline_success == 1
    return evidence


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Repeated contextual-memory fixture benchmark")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="skynet-memory-benchmark-") as directory:
        results = benchmark(Path(directory))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2) + "\n")
