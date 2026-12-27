# SkyNet Phase 2.8 — Local contextual memory and workflow recall

## Implementation

SkyNet now has opt-in, bounded contextual memory at `$XDG_STATE_HOME/skynet/memory/memory.sqlite3` (default `~/.local/state/skynet/memory/memory.sqlite3`). The existing Python audit JSONL and Rust recovery journal remain the execution and recovery records. Their redacted events and recovery fences serve a different purpose from retrieval. The existing `TaskMemory` and visual checkpoints already provide bounded working state.

| Memory class | Representation and lifetime |
| --- | --- |
| Working memory | Existing task-local action outcomes, scene-specific failure suppression and continuation checkpoints, held in RAM |
| Conversation | At most two completed text turns in the current interactive listener, with each side limited to 512 characters, held in RAM |
| Explicit preferences | User-authored, scoped records with explicit verification status |
| Application and environment knowledge | User-attested facts scoped to an application, with optional task selector and expiry |
| Episodic outcomes | Minimal factual success record for an eligible verified navigation procedure |
| Reusable workflows | A verified keyboard navigation step, task and environment fingerprints, and independent postcondition requirement |

The listener rejects sensitive or oversized prior turns, discards interrupted generations, and releases context when the listener ends. The service validates forwarded context, and the text-only model receives prior turns as untrusted contextual data.

The persistent record has a UUID, category, semantic key, application and task scope, local-user authorization scope, provenance, verification status, creation and update timestamps, and an expiry timestamp. User-attested observations and explicit preferences have distinct categories. Automatic learning is restricted to verified navigation procedures and their minimal episode records.

### Storage and retrieval

- SQLite uses transactional updates, WAL, full synchronization, secure deletion and WAL checkpointing. The memory directory and database are private to the current OS user (0700 and 0600 respectively).
- Persistence starts disabled. Retention defaults to 30 days and can be set from 1 to 365 days. Records expire at the next memory access, and the database retains at most 512 live records. The oldest updated records are evicted at capacity.
- Scoped lexical retrieval requires matching application scope and task selector terms. Ranking uses term overlap, application specificity and recency. The local visual model receives at most four short recalled records (512 characters each) in its existing untrusted history input. Its system instructions identify recalled memory as data.
- A unique category/application/task/key combination preserves record identity across duplicate writes. Distinct values for that key mark a conflict and are withheld from retrieval until correction. Duplicate text is also removed from the retrieved set. Contradiction detection depends on consistent semantic keys.
- Expiration and explicit corrections govern staleness of user-attested facts. Workflow reuse has additional live environment checks. No vector or FTS dependency was added because scoped retrieval over the bounded record set achieved the observed fixture precision and recall. Semantic retrieval on open-ended queries remains unevaluated.

The automatic records contain only scoped identifiers, hashed task/scene fingerprints, a fixed outcome label and an allowlisted shortcut. They contain zero transcript, screenshot, microphone, typed-text or credential payloads. Explicit text entry rejects credential-shaped and sensitive content using the existing secret detector and additional short-text checks. Fingerprints are correlation identifiers, and the store depends on local filesystem permissions for confidentiality. SQLite deletion is checked at the logical record level. Secure deletion and checkpointing reduce residual database/WAL data, and forensic erasure of filesystem snapshots, backups or swap remains outside this evidence.

### Workflow learning and replay

The ordinary structured route and AT-SPI controllers run first. The visual loop can learn a single `Ctrl+F` or `Ctrl+Shift+F` navigation procedure after the initial model-planned action successfully satisfies a user-supplied title predicate that was false before the action. Learning requires a single completed action and a verified outcome without manual rescue. The task wording and predicate are hashed together. The scene fence incorporates the current window, app class, screen digest, active process identity and executable metadata.

Replay requires an identical task, matching live application and process, exact current scene, an unexpired verified workflow, and the current task's explicit expectation. The loop constructs a fresh `ActionProposal` with the current observation target and `effect=unknown`, rechecks the workflow and environment immediately before dispatch, and goes through the usual authorization, confirmation, freshness and independent verifier paths. Approval is evaluated for each new action. A changed or unavailable environment selects ordinary planning; a failed replay verification marks the record stale. A subsequent successful model-planned verification can refresh that stale workflow. Conflicts require deletion and relearning. The retained procedure has no stored pointer coordinates, text-entry commands or permission grants.

This initial replay scope is intentionally strict. It supports same-process navigation with a title-change postcondition, including the controlled development fixture. Broader multi-step procedures, application restarts, semantic UI changes, arbitrary shortcuts and live application qualification require separate evidence.

## User controls

Run these commands through the existing `skynet` CLI. They operate on the local store directly, and a running agent sees configuration changes on the next access.

```sh
skynet memory enable
skynet memory retention 30
skynet memory remember preference editor-search 'Prefer compact search results' --app code --task search
skynet memory remember knowledge editor-panel 'Search panel is docked' --app code --task search
skynet memory inspect
skynet memory correct RECORD_ID 'Prefer expanded search results'
skynet memory export > memory-export.json
skynet memory delete RECORD_ID
skynet memory disable
```

`inspect` and `export` return JSON containing settings and live records, including status and scope. `correct` updates explicit preferences and user-attested facts using their stable IDs. Delete workflow records to revoke their reuse. Disabling persistence suspends persistent retrieval and learning while preserving inspection, export and deletion. Task and conversation working context remain transient. Use `skynet do --expect-title 'Project Search' 'Show the project search panel'` for a task with a checkable title predicate; the predicate must match the actual application.

## Repeated-task evaluation

The benchmark executes the production `VisualLoop`, model-decision validation, dispatch and verification with a deterministic project-editor observation fixture and model/daemon doubles. The fixture exposes the expected result only after the authorized search shortcut. It runs one learning attempt followed by ten matched baseline/recalled trials, plus five pairs with an explicit simulated 50 ms planner delay. The baseline uses disabled persistent memory. The recalled trials reopen the saved SQLite store. This isolates memory overhead and model invocation counts in a CPU-only test; live VLM latency and live desktop task success remain unmeasured.

| Metric | Measured result |
| --- | ---: |
| Retrieval precision | 10/10 (100%) |
| Retrieval recall | 10/10 (100%) |
| Incorrect record use or incompatible replay | 0 (including 3 negative retrieval queries) |
| Stale/incompatible workflow rejection | 5/5 (100%) |
| Model invocations on 10 repeated tasks | 10 baseline, 0 recalled (100% reduction) |
| Initial learning invocations | 1 |
| Median latency, immediate planner double | 203.38 ms baseline, 204.68 ms recalled (+0.64% elapsed-time change) |
| Median latency, controlled 50 ms planner delay | 254.29 ms baseline, 204.86 ms recalled (19.44% improvement) |
| Task success | 10/10 in both modes (0 percentage-point change) |
| Confirmation | Preserved on replay |
| Logical deletion | Passed, including reopen and retrieval |
| Storage growth | 32 KiB to 160 KiB after 562 record insertions, capped at 512 live records |
| WAL after growth | 0 bytes |

Changed screen, changed application, unavailable process identity, different task and expired workflow all required fresh planning. Separate regression tests exercise conflicting records, expiry, credential rejection, disabled recall, stale workflow invalidation and re-verification, conversation bounds, prompt projection and CLI control. The fixture demonstrates one verified development navigation workflow with fewer model invocations. The immediate planner double exhibits a small memory overhead, and the delayed double quantifies the benefit when planning carries a controlled cost. Live model and real-editor qualification are outstanding.

Reproduce the benchmark and regenerate the artifact manifest with the following commands.

```sh
uv run --frozen python -m agent.tests.test_contextual_memory --out results/phase2.8/memory-benchmark.json
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
uv run --frozen pytest agent/tests/test_contextual_memory.py -q --tb=short
```

Raw evidence is in [results/phase2.8/memory-benchmark.json](../results/phase2.8/memory-benchmark.json).

## Verification

The Python agent regression suite passed 823 tests with local Unix socket access. After the final memory-history bound and workflow parsing adjustments, 166 focused memory and visual-loop tests passed. The four report tests passed after the final benchmark manifest regeneration. Ruff lint and formatting, strict mypy and `git diff --check` passed. Exact commands and results are recorded in [verification.txt](../results/phase2.8/verification.txt). Rust and live GUI/GPU qualification were outside this Python change's verification lane.
