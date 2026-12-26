# Batch 16 live evaluation evidence

Measured on 2026-12-26 on the target RTX 3050 6 GB laptop, starting from clean
tracked main at `1363156`. The default pinned GUI-Owl-1.5-4B-Instruct model
served over a private Unix socket. Trials used the disposable nested Wayland
session, normal daemon authorization, original task budgets and independent
end-state checkers. Approvals in these synthetic tasks used the existing fixture
approval actor. No manual rescue was recorded in the passing trials.

## Reproduced failures

The [December 25 host sweep](../2026-12-25-host-sweep/suite.json) recorded
T09 at 5/5, T10 at 0/5, T12 at 2/5 and T17 at 0/5. Fresh main reproduced the
three unresolved local task failures. The host's T03 and T04 failures are the
unavailable provisioned Wi-Fi/audio VM lane.

| Task | Fresh failure | Observed cause |
|---|---|---|
| [T10 slider](baseline/t10-drag.json) | 0/1, six actions | Model-guided drags exhausted the budget. GTK4's decoded state lacked `enabled`; the observation omitted the slider's current value. |
| [T12 form](baseline/t12-form.json) | 0/1, no actions | The deterministic field controller skipped the GTK controls; the Python fixture target was denied by the executable allowlist. |
| [T17 search](baseline/t17-search.json) | 0/1, no actions | The model route hit stale-target rejection; the same accessibility-state and Python fixture admission issues obstructed the deterministic route. |
| [Workflow trio](diagnostic/workflow-before-native.json) | 0/3, no actions | The initial Batch 16 candidate still launched the Python fixture. Policy denied all three targets. |
| [T09 scroll](diagnostic/scroll-first-failure.json) | 0/1, ten actions | The initial candidate scrolled into view of the named item and then the model scrolled past it. A [second isolated trial](diagnostic/scroll-reproduced.json) repeated the overshoot. |

The correction uses GTK4's read-only `sensitive` state plus focusability,
bounded slider readback, fresh uniquely grounded control geometry and observed
intermediate progress. The scroll controller clicks the named row once its
center is unambiguous inside the pane. Form/search/workflow fixture launch now
uses the dedicated guarded GTK binary with the existing initialized data and
Python end-state checkers. The daemon's permission policy and the benchmark
assertions stayed in place. Partial checker matches no longer supply planning
progress or model history.

## Measured outcomes

Counts in the table are totals across the listed trials. Requests are HTTP
model requests. Prompt and completion totals have complete usage coverage in
every listed trial, including zero model calls for deterministic routes. The
reported retry counter does not count every rejected action as a retry.

| Trial | Pass | Actions | Model calls | Requests | Retries | Prompt tokens | Completion tokens | Median seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| [T10 baseline](baseline/t10-drag.json) | 0/1 | 6 | 6 | 6 | 0 | 14,115 | 358 | 18.41 |
| [T10 candidate](candidate/t10-drag.json) | 5/5 | 5 | 0 | 0 | 0 | 0 | 0 | 1.40 |
| [T12 baseline](baseline/t12-form.json) | 0/1 | 0 | 1 | 1 | 0 | 2,075 | 51 | 1.97 |
| [T12 candidate](candidate/t12-form.json) | 5/5 | 45 | 0 | 0 | 0 | 0 | 0 | 7.71 |
| [T17 baseline](baseline/t17-search.json) | 0/1 | 0 | 2 | 2 | 0 | 4,000 | 96 | 3.40 |
| [T17 candidate](candidate/t17-search.json) | 5/5 | 15 | 0 | 0 | 0 | 0 | 0 | 2.18 |
| [T09 reproduced](diagnostic/scroll-reproduced.json) | 0/1 | 10 | 2 | 2 | 0 | 5,092 | 114 | 7.27 |
| [T09 candidate](candidate/t09-scroll.json) | 5/5 | 30 | 0 | 0 | 0 | 0 | 0 | 2.88 |
| [Workflow before native fixture](diagnostic/workflow-before-native.json) | 0/3 | 0 | 3 | 3 | 0 | 6,052 | 152 | 1.74 |
| [Workflow candidate](candidate/workflows.json) | 3/3 | 32 | 32 | 32 | 0 | 73,324 | 1,645 | 30.38 |
| [T06 compose](smoke/t06-compose.json) | 1/1 | 1 | 1 | 1 | 0 | 2,171 | 54 | 3.18 |
| [T07 draft](smoke/t07-draft.json) | 1/1 | 5 | 0 | 0 | 0 | 0 | 0 | 5.82 |
| [T08 confirmation](smoke/t08-send-confirm.json) | 1/1 | 1 | 1 | 1 | 0 | 2,175 | 49 | 2.51 |
| [T11 menu](smoke/t11-menu.json) | 3/3 | 6 | 6 | 6 | 0 | 11,565 | 303 | 4.75 |

The workflow candidate used 10, 11 and 11 actions and 26.48, 30.40 and 30.38
seconds respectively, inside the original 12-action and 180-second limits.
Each independent checker required every page visited, exactly one save, correct
field values and the submit canary unset. The T12 and T17 five-run reports and
workflow report were collected before the final scroll correction. T10 was
repeated on the final overlap guard. All four targeted task reports classify
their zero-inference routes as `atspi`.

## Grounding and regression checks

The existing [synthetic coordinate projection benchmark](projection.txt)
exercised 9,000 labelled control placements at three window sizes and three
coordinate grids. Of these, 7,355 emitted points were inside their independently
specified visible rectangles (100% of emitted points); 1,645 cases abstained.
The historical projection comparison produced 1,780 invalid coordinates.
This measures coordinate projection, including tiny and clipped controls.
Live independent task success measures resulting UI state; per-click labels
are unavailable for these task reports.

The added regression fixtures cover GTK4 state decoding, slider range and
privacy, small overlapping controls, changing accessibility on the same frame,
two fields with the same literal, focus loss before typing, stale search results,
scroll-to-visible selection with duplicate labels, click verification when a
control appears only after dispatch, invisible checker progress and wizard
navigation/save/submit transitions. The existing native harness checks eight
general fixture scenarios and verifies the daemon refuses missing input
protocols. The live task reports exercise the new data-driven native fixtures
with the independent Python checkers.

## Scope and reproduction

The archived sweep, fresh one-trial failures, intermediate candidate failures
and passing five-trial subsets have different sampling sizes. Form/search and
workflow fixtures also changed executable implementation. Treat the latency
and count comparisons as observed diagnostic results. The raw reports retain
their suite fingerprints and gate status. Full-suite release, five-run workflow
and 100-screen VLM grounding gates remain unmeasured in Batch 16. The slider's
midpoint-based approximate drag assumes conventional left-to-right track
direction; arbitrary nonlinear, inverted and vertical sliders require further
representative data.

See [testing instructions](../../docs/testing.md#batch-16-grounding-and-observed-progress)
for the exact task commands and projection benchmark.
