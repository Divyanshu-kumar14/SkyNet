"""Measure matched sequential desktop task latency with controlled runner work."""

import json
import statistics
import time

from skynet_agent.runtime import AgentSupervisor, TaskOutcome


def runner(context):
    assert context.is_execution_allowed()
    time.sleep(0.002)
    return TaskOutcome(None, True)


def main():
    supervisor = AgentSupervisor()
    supervisor.start()
    samples = []
    try:
        for i in range(600):
            start = time.perf_counter_ns()
            assert supervisor.submit(runner).wait(2).ok
            if i >= 100:
                samples.append((time.perf_counter_ns() - start) / 1_000_000)
    finally:
        assert supervisor.shutdown()["clean"]
    print(
        json.dumps(
            {
                "samples": len(samples),
                "runner_sleep_ms": 2,
                "p50_ms": statistics.median(samples),
                "p95_ms": sorted(samples)[474],
            }
        )
    )


if __name__ == "__main__":
    main()
