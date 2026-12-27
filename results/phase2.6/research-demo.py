"""Live public-doc research using the same supervised plan/revision machinery.

Run outside the isolated desktop agent, with read-only public HTTP access.
The deterministic gate represents an obsolete search waiting to start.
"""

import json
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from skynet_agent.runtime.plans import TaskPlan
from skynet_agent.runtime.supervisor import AgentSupervisor, TaskOutcome
from skynet_agent.runtime.tasks import ExecutionClass

ROOT = Path(__file__).resolve().parent
BOOK = "https://doc.rust-lang.org/book/ch01-02-hello-world.html"
EXAMPLE = "https://doc.rust-lang.org/rust-by-example/hello.html"
REQUIREMENT = "Restrict results to official documentation and beginner-friendly examples."


def research():
    entered = threading.Event()
    calls = []
    fetched = []
    supervisor = AgentSupervisor()
    plan = TaskPlan.create(
        "Research Rust learning resources",
        "background_worker",
        "HTTP success, official domain, introductory runnable example",
        [
            "Read the Rust Book first-program chapter",
            "Research additional sources",
            "Compile the recommendations",
        ],
    )

    def fetch(url, title, description):
        parsed = urlparse(url)
        assert parsed.scheme == "https" and parsed.hostname == "doc.rust-lang.org"
        body = subprocess.check_output(["curl", "-fsS", "--max-time", "15", url])
        assert b"println!" in body and b"Hello" in body
        fetched.append(url)
        return {
            "url": url,
            "title": title,
            "description": description,
            "http_verified": True,
            "beginner_example": True,
        }

    def run(ctx, current, step):
        calls.append(
            {"step_id": step.id, "revision": current.revision, "instruction": step.instruction}
        )
        if step.id == "s1":
            return TaskOutcome(
                fetch(
                    BOOK,
                    "The Rust Programming Language — Hello, World!",
                    "Write, compile and run a first Rust program.",
                ),
                True,
            )
        if step.id == "s2":
            if REQUIREMENT not in current.constraints:
                ctx.report_phase("waiting_for_search")
                entered.set()
                assert ctx.cancel_event.wait(10), "obsolete search was not fenced"
                return TaskOutcome(None, False, "plan_superseded", True)
            return TaskOutcome(
                fetch(
                    EXAMPLE,
                    "Rust by Example — Hello World",
                    "Edit and run an introductory example.",
                ),
                True,
            )
        sources = [json.loads(entry["result_json"]) for entry in current.completed]
        assert len(sources) == 2 and all(
            item["beginner_example"] and urlparse(item["url"]).hostname == "doc.rust-lang.org"
            for item in sources
        )
        return TaskOutcome(sources, True)

    supervisor.start()
    try:
        handle = supervisor.submit_plan(
            plan,
            run,
            correlation_id="rust-research",
            execution_class=ExecutionClass.BACKGROUND_READ_ONLY,
        )
        assert entered.wait(20), "first official resource was not verified"
        before = supervisor.inspect_plan(handle.task_id)
        start = time.monotonic_ns()
        ack = supervisor.modify_plan(handle.task_id, "add_requirement", REQUIREMENT)
        acknowledgement_ms = (time.monotonic_ns() - start) / 1e6
        outcome = handle.wait(30)
        assert outcome is not None and outcome.ok
        after = supervisor.inspect_plan(handle.task_id)
        assert fetched == [BOOK, EXAMPLE]
        assert after["completed_steps"][0] == before["completed_steps"][0]
        assert after["plan_revision"] == 2 and after["state"] == "completed"
        assert after["constraints"] == [REQUIREMENT]
        return {
            "evidence_kind": "live public HTTP research, controlled search-admission gate",
            "before": before,
            "ack": ack,
            "after": after,
            "step_attempts": calls,
            "recommendations": outcome.value,
            "http_requests": fetched,
            "metrics": {
                "acknowledgement_ms": round(acknowledgement_ms, 3),
                "fencing_ms": ack["fence_ms"],
                "replanning_ms": after["modifications"][0]["replan_ms"],
                "verified_completed_steps_reused": 1,
                "unnecessary_repeated_http_requests": 0,
                "obsolete_search_requests_dispatched": 0,
                "task_completion_rate": 1.0,
                "constraint_adherence": 1.0,
            },
        }
    finally:
        assert supervisor.shutdown()["clean"]


if __name__ == "__main__":
    result = research()
    (ROOT / "research.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["metrics"]))
