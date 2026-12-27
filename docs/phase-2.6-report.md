# Phase 2.6 — Dynamic task replanning and interruptible execution

## Implementation

Active conversational desktop tasks now have a bounded, inspectable plan in the existing runtime supervisor. A plan retains the task ID, objective, user constraints, execution limits, revision, stable step IDs, serial dependencies, capabilities, resource requirements, verification conditions, verified completed steps and external-effect records. The default plan contains one step. Callers can supply ordered steps to establish finer reuse boundaries.

The authenticated local agent control socket supports plan inspection and modification. The CLI exposes the same operations. An ambiguous implicit task reference fails and requires an explicit ID. The voice review path resolves the task and captures its revision before asking for confirmation. Screen observations and tool outputs have no plan-modification authority.

| Operation | Behavior |
|---|---|
| Add requirement | Adds an explicit constraint to the remaining work |
| Change constraints | Replaces the explicit constraints at the user's request |
| Replace remaining | Supersedes unfinished steps and allocates new step IDs |
| Remove step | Removes an unexecuted step; a later pending step can be removed at the current step boundary |
| Priority | Updates the scheduling priority |
| Cancel | Uses the existing cancellation and daemon-fencing path |

Task pause and resume are unavailable because native desktop actions lack safe suspension semantics.

### Replanning transaction

1. Resolve the active task and validate the operation, expected revision and bounded candidate plan.
2. Cancel the obsolete execution token and fence its daemon generation when the active step is affected. Revoked generations cannot authorize new proposals or confirmations.
3. Wait for old execution to quiesce. Reconcile potentially committed native effects against the daemon audit trail. A failed fence or unresolved effect blocks continuation.
4. Publish the revised remaining plan with verified prior steps and effect records intact. Existing execution limits and confirmation requirements carry forward.
5. Admit an eligible new step using a fresh execution generation and resource lease. A concurrent cancellation takes precedence.

The plan is limited to eight remaining steps, eight revisions, 24 combined completed and remaining steps, and 6,000 encoded plan-text characters. Individual text inputs are limited to 2,000 characters. Only one modification can be pending per task. Model context includes the current step, explicit constraints, compact verified work and relevant effect information. Previously completed verified steps are retained and skipped. An interrupted desktop step may require fresh observation and verification of partial progress. The journal records potentially committed effects and their reconciliation status, with no implied rollback.

Explicit constraints and verification requirements survive replanning. General natural-language constraint interpretation still depends on the model and existing policy and verification mechanisms. Callers should use explicit plan constraints and verification expectations when a condition must be retained across steps. Plans and revisions reside in the running agent's task registry.

## Usage

```sh
skynet do --async 'Prepare the workspace' \
  --step 'switch to workspace 1' \
  --step 'click the filter button' \
  --step 'switch to workspace 3'
skynet plan TASK_ID
skynet modify --task-id TASK_ID --revision 1 replace_remaining 'switch to workspace 2'
skynet modify --task-id TASK_ID add_requirement 'Keep existing documents open'
skynet cancel TASK_ID
```

The voice review accepts phrases such as “show task plan,” “modify current task to switch to workspace 2,” “restrict the results to official documentation and beginner-friendly examples,” “add requirement keep the documents open,” “change task constraints to use official sources,” “remove step s2,” and “set task priority to high.” Explicit revisions are useful when issuing changes from an earlier inspection.

## Demonstrations and measurements

Measurements use the same supervisor revision transaction. Acknowledgement is the operation round-trip in the caller, fencing is measured from receipt to confirmed fence, and replanning is measured from receipt to publication of the revised plan. They are single controlled observations in the development environment, with no production latency claim.

| Metric | Live research | Native desktop |
|---|---:|---:|
| Modification acknowledgement | 0.167 ms | 1.865 ms |
| Execution fencing | 0.116 ms | 1.114 ms |
| Replanning | 0.288 ms | 4.671 ms |
| Verified completed steps reused | 1 | 1 |
| Unnecessary repeated actions | 0 | 0 |
| Obsolete external actions dispatched | 0 | 0 |
| Completed tasks | 1/1 | 1/1 |
| Constraint adherence | 1/1 | 1/1 |

### Rust learning resources

The task first fetched the Rust Book's introductory program chapter. While the next search was held at a deterministic admission gate, the requirement was added to restrict results to official documentation and beginner-friendly examples. Revision 2 retained the verified chapter, fetched Rust by Example, and compiled both results. Exactly two successful HTTP requests were required and the obsolete search dispatched zero requests. The resulting recommendations are:

- Write, compile and run a first program in [The Rust Programming Language — Hello, World!](https://doc.rust-lang.org/book/ch01-02-hello-world.html).
- Edit and run the introductory [Rust by Example — Hello World](https://doc.rust-lang.org/rust-by-example/hello.html) example.

This demonstration uses real public HTTP requests in a trusted standalone read-only runner registered with the same supervisor; the production agent retains its existing network isolation. Search admission and the modification input are controlled by the harness. Voice parsing and confirmation are tested separately.

### Desktop modification

The disposable nested Wayland session started with an ordered plan to switch to workspace 1, click a fixture button and switch to workspace 3. After the first step verified, the model fixture held the second step in inference. The modification replaced both remaining steps with a switch to workspace 2. The control socket acknowledged the fence for generation 2. Generation 3 executed the new step, and the compositor reported workspace 2. The daemon journal contained exactly two dispatched actions, one for each verified workspace step. The stable task ID was retained and the interrupted effect record was reconciled.

The native run uses a controlled model response and the real daemon, compositor and journal. A concurrent harness attempt timed out during capture preflight; isolated reruns completed and the table uses the final successful run.

## Deterministic verification

The tests gate obsolete attempts during inference/proposal, confirmation, desktop execution and verification. All four stale execution contexts must reject authorization even after the new revision starts. Resource-waiting coverage exercises queued modifications, reprioritization, ambiguity and cancellation. Further cases check the revision cap, failed-fence handling, the service control endpoint, preservation of current execution when deleting a later step, and natural voice commands. The daemon lifecycle test checks stale-generation rejection and permits the new generation; the confirmation test checks revocation of pending confirmations and preserved policy. These are deterministic checks of the stated boundaries, with the desktop demonstration providing native integration evidence.

See [verification results](../results/phase2.6/verification.txt), [research evidence](../results/phase2.6/research.json) and [desktop evidence](../results/phase2.6/desktop.json).

### Reproduction

```sh
.venv/bin/pytest agent/tests/test_replanning.py agent/tests/voice/test_streaming.py -q --tb=short
cargo test --locked -p skynetd --test lifecycle task_fence_and_health_are_independent_of_blocked_execution
cargo test --locked -p skynetd --test confirmation task_fence_revokes_pending_confirmation_and_preserves_policy
.venv/bin/python results/phase2.6/research-demo.py
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service --phase26-demo
```

The research script requires public HTTP access. The desktop harness requires the native build and nested session prerequisites in [testing.md](testing.md). Timing measurements vary on reruns. The desktop harness prints the evidence as JSON to stdout.
