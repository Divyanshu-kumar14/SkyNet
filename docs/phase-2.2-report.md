# SkyNet Phase 2.2 — Bounded Concurrent Background Execution

This phase follows the concurrent execution scope in Plan.md lines 111–193. Commit `20838c7` used “2.2” for the async CLI, task controls, and live llama-server cancellation check. It predates the scheduler described here. Phase 2.2 evidence lives in [results/phase2.2](../results/phase2.2/).

## Architecture and authority

| Execution class | Entry points | Admission and authority |
| --- | --- | --- |
| Foreground interaction/control | Status, tasks, task status, cancellation, resume | Reserved same-UID control listener with eight connections. No execution permit. A desktop instruction uses the desktop lane. |
| Independent read-only background | `agent.background`, `skynet background` | Two workers and 16 waiting tasks. Typed operations receive only validated arguments and a cancellation event. |
| Exclusive desktop mutation | `agent.do`, `agent.submit`, `agent.continue` | One worker and 16 waiting tasks. FIFO preserves the daemon’s monotonic task-generation fence. Desktop ownership still requires a Python lease and Rust authorization. |
| Model inference | Standalone `agent.propose` and model exchanges inside desktop tasks | One standalone proposal worker and four waiting proposals. The shared transport controller admits one actual inference exchange and 32 waiting exchanges. |
| Safety/emergency control | `agent.stop`, P0 failures, independent daemon stop | Reserved agent control path, synchronous P0 bypass, and the daemon’s own stop path. Decoder output cannot select these capabilities. |

The supervisor remains the owner of execution admission. It reserves a lane slot under its state lock before submitting an item to the existing executor. The executor has four threads, one per combined lane slot. The queues have separate capacities so a full background or proposal queue leaves desktop capacity available. Background high-priority work can overtake a waiting normal-priority item three times once that item reaches the head of its lane. The model controller retains its three-foreground-exchange fairness rule.

The order is service control lock → supervisor state → registry → token. A desktop worker reserves its slot, acquires the desktop lease, and may then wait for shared model admission. A standalone proposal never acquires the desktop lease. Background work acquires neither desktop ownership nor a model exchange slot. The model controller’s lock covers its own queue bookkeeping. Socket fences, model I/O, observer callbacks, and worker joins happen outside the supervisor state lock. No worker waits for another worker in order to release a slot.

Waiting cancellation removes the queued item and resolves its handle immediately. Active cancellation revokes the token and holds the slot until the worker exits. Only desktop cancellation requests a Rust generation fence. A model caller can finish before its HTTP exchange drains, so the model controller retains the physical exchange permit and fences further inference if backend termination is uncertain. Stop closes admission, pauses model admission, and cancels applicable tasks. Resume still requires the current stop transaction to complete successfully and execution workers to quiesce.

## Background operations and task state

- `system_resources` reports CPU count, load average, and physical memory.
- `service_health --port PORT` sends a bounded `HEAD /health` to `127.0.0.1` on an explicit development port in the agent’s network namespace. It reports only health and status code. The packaged service’s network namespace stays in place.
- `project_inspect --directory /absolute/project` samples one explicitly named directory. It opens each directory component relative to its parent descriptor, rejects symlink traversal, skips hidden entries and symlinks, and never reads file contents.
- `log_analyze --stdin` counts severity labels in explicitly supplied text. `document_summarize --stdin` extracts up to three headings or opening lines from explicitly supplied text. Both cap input at 16,384 characters and run locally without invoking a model.

Each background task is independent. This phase has no task dependency graph or spawned task hierarchy. A desktop task’s inference exchange is part of its own execution, under the shared model controller. Task snapshots expose the execution class, required resources, waiting resource, priority, phase, generation, revision, and terminal outcome. Queued tasks expose their requested resource until admission. A running task waiting for inference reports that resource explicitly.

The registry retains up to 256 records under the default configuration and stores at most 4 KiB of serialized output per successful background task. The same-UID task-status endpoint returns the result. Listing and events expose metadata. The task list supports a `before_generation` cursor and limits page size to the control frame budget. Each notification carries the captured task revision. Clients should ignore older revisions and reconcile with `agent.task_status` after gaps, or page through `agent.tasks` to recover inventory. The bounded event bus may coalesce or drop progress. Terminal snapshots reject late progress, and cancelled background or proposal results are discarded.

## Phase 2.1.2 carry-forward

The focused suites cover the pending/failed stop acknowledgement latch, stale resume epochs, separate control listener, execution fencing, and single shared model-transport admission. The Phase 2.1.2 qualification remained **CONDITIONAL GO**. It records intermittent fail-closed `stale_target` during live combined attempts and 3,578 retained in-process RSS samples in `scripts/qualify-runtime`. The Phase 2.2 soak streams samples to disk and uses a bounded latency histogram. [Phase 2.1.2 report](phase-2.1.2-report.md)

## Changed files

| Paths | Change |
| --- | --- |
| `agent/skynet_agent/runtime/{supervisor,tasks,events}.py` | Per-lane admission, revisioned resource metadata, bounded results, cancellation, and shutdown. |
| `agent/skynet_agent/runtime/background.py` | Validated read-only operation implementations. |
| `agent/skynet_agent/{service,cli}.py` | Typed background IPC/CLI, standalone proposal admission, control classification, and task result access. |
| `agent/tests/test_background_runtime.py` | Barrier-driven contention, queue limits, priority fairness, cancellation races, failure isolation, shutdown, stale results, and authority checks. |
| `scripts/test-agent-service`, `scripts/qualify-background-runtime` | Disposable real desktop/model scenarios and mixed-workload qualification. |
| `RESULTS.md`, `results/phase2.2/` | Generated artifact manifest and qualification evidence. The manifest update adds rows for this phase and the existing Phase 2.1.2 evidence. |

## Verification

| Gate | Evidence |
| --- | --- |
| Targeted deterministic tests | 184 passed. The tests cover all four execution slots, inter-lane isolation, queue saturation, cancellation while queued or running, priority fairness, worker failure, stale results, and bounded shutdown. |
| Repository checks | Exit 0. Lockfile check, Cargo formatting, locked build, Clippy and workspace tests, Ruff lint and formatting, and mypy all passed. Pytest passed 888 tests. The initial run had one generated manifest mismatch, resolved by adding artifact rows and preserving the prior rows. `git diff --check` passed. |
| Synthetic matched single-task latency | 500 sequential desktop calls in each of two runs per version, with identical 2 ms runner work. Under concurrent host load, mean-of-run p50 was 2.677 → 2.697 ms (+0.735%) and p95 was 3.062 → 3.110 ms (+1.581%). This measures runtime overhead with a controlled runner. |
| Nested developer service and Firefox | The actual loopback health endpoint returned 204, the third request was accepted and independently cancelled, and status IPC took 1.727 ms. The Firefox task made observable progress then failed closed with `stale_target`, zero model calls, and zero executed actions. The same Firefox failure occurred with the background exercise disabled. Successful Firefox launch overlap remains **UNVERIFIED**. |
| Live stop across services | In an isolated nested session, one stop cancelled an actual standalone model request and a held background health check. The daemon acknowledged stop in 1.091 ms and the model exchange drained. The separate native stop harness passed 20/20 global-stop trials and observed its last typing, modifier-hold, and drag events in 8.013, 8.603, and 8.117 ms. |
| Live supervised desktop inference and task fence | The nested task failed with `observation_failed` and `no_fresh_frame` before model admission, with zero actions and zero model calls. The direct model probe passed cancellation, backend drain, health recovery, and follow-up inference. A simultaneous live supervised desktop inference cancellation with Rust task-fence acknowledgement remains **UNVERIFIED**. |
| Mixed-workload soak | Passed 3,600.355 s over real local IPC with controlled desktop and model implementations. Nine producers and two subscribers exercised 671,263 accepted tasks and 357 stop/resume cycles. Across 34,248 control status calls, p95 was at most 8 ms. Peak occupancy was one desktop owner, one model exchange, and two background workers. Background tasks reported zero executed actions. No unexpected workload outcomes or unresolved workers were reported. |

The first smoke exposed why the desktop lane must remain FIFO. Priority reordering let a newer desktop generation retire an older queued generation. The final scheduler retains FIFO for desktop execution, and the final smoke observed one desktop owner, one model exchange, and two background workers.

In 714 workload samples, threads ranged from 21 to 25 and open descriptors from 20 to 31. After shutdown they returned to one thread and five descriptors, compared with one and four before startup. Workload RSS rose from 52.81 to 57.86 MiB, with a 57.87 MiB peak. RSS was 56.64 MiB at 30 minutes and 57.52 MiB after shutdown. The run verifies the configured queue and worker bounds. It leaves long-run RSS stability open because RSS continued to rise slowly. [Soak summary](../results/phase2.2/soak-60m.json) · [Resource samples](../results/phase2.2/soak-60m.samples.jsonl)

```sh
UV_CACHE_DIR=/tmp/skynet-phase22-uv ./scripts/check
UV_CACHE_DIR=/tmp/skynet-phase22-uv uv run --frozen --no-sync pytest agent/tests/test_background_runtime.py agent/tests/test_runtime.py agent/tests/test_service.py agent/tests/test_model_admission.py agent/tests/test_llama_client.py agent/tests/test_cli.py -q --tb=short
PYTHONPATH=agent .venv/bin/python scripts/qualify-background-runtime --seconds 3600 --out results/phase2.2/soak-60m.json
git diff --check
```

See the [complete command log and raw outcomes](../results/phase2.2/verification.txt) for the nested compositor, live model, benchmark, and lint checks.

## Readiness

**CONDITIONAL GO.** The bounded runtime met the concurrency and control latency targets in the soak. Deterministic tests verified the read-only capability boundary and cancellation races. The matched synthetic p95 regression was 1.58%, below the 5% target. Live Firefox overlap and live supervised inference cancellation with a Rust task fence remain **UNVERIFIED**. The Firefox comparison failed closed with the same `stale_target`, so these trials cannot establish a live desktop success rate. Long-run RSS stability remains open.

The health endpoint is limited to the agent’s own network namespace. Directory scans are bounded by entry count and check cancellation between operations. Filesystem calls themselves depend on the filesystem returning, so stalled workers retain their admission slots and are reported at shutdown. The read-only boundary consists of typed, fixed implementations in the agent process. The Rust daemon remains the authority for desktop mutation, and the single-model guarantee covers the service’s shared transport.
