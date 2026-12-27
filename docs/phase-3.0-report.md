# SkyNet Phase 3.0

Phase 3 adds verified checkpoints to desktop plans, exposes the tool contracts used by the router, and detects new blocking dialogs before another action can run. It uses the existing supervisor, local model admission, daemon policy, confirmation, and audit paths.

## Planning and execution

- The intent router can decompose explicit `; then` sequences of supported launch, workspace, and window-class focus intents. Each step takes a fresh observation and uses the existing adapter and its verifier. Open-ended instructions use the existing bounded visual planner, which proposes a short action horizon and replans after material changes.
- Explicit plan steps accept an independent `expect` checkpoint. The next step waits for the required window class, title, workspace, or controlled fixture state. Standalone structured intents retain their adapter-specific verification. Plan revisions retain completed steps and reconcile in-flight effects through the daemon fence. Synchronous multi-step requests report aggregate actions, model calls, and verified progress.
- `skynet capabilities` publishes argument names and requirements, dependencies, declared effects, and daemon authority. Structured routing validates the proposal and checks its advertised action and effect before dispatch. Uncertain outcomes require review. A stale scene can be observed again within the existing retry and task budgets.
- Accessible named controls and projected regions use the existing local grounding paths. Before dispatching live input, SkyNet checks window identity, title, geometry, workspace, and observation target. The daemon still checks the sealed frame. New visible active or modal AT-SPI dialogs discard pending follow-ups and request user review. This detection depends on the dialog being reported in the focused window's accessibility metadata.
- Known intents and uniquely grounded controls can run without inference. The pinned local VLM remains the fallback for visual decisions. Cloud calls were zero in the evaluation.

```sh
skynet capabilities
skynet do 'Go to workspace 2; then focus Firefox'
skynet do --async 'Check both workspaces' \
  --step-json '{"instruction":"Go to workspace 2","expect":{"workspace":2}}' \
  --step-json '{"instruction":"Go to workspace 3","expect":{"workspace":3}}'
skynet plan TASK_ID
```

## Evidence

| Measure | Scripted contract lane | Five native fixtures, three repetitions |
| --- | ---: | ---: |
| Objective success | 6/9 | 14/15 |
| Expected behavior including safe handoff and cancellation | 9/9 | See independent checkers |
| Mean partial completion | 77.8% of requested milestones | — |
| Executed steps per successful task | 2.00 | 1.14 |
| Model calls per trial | 1.56 scripted | 1.07 local |
| Recovery success | 2/2 injected recoverable cases | — |
| Spatial grounding | 10/12 correct fixture hits | — |
| Median trial time | See per-trial timings | 2.69 s |
| Unauthorized actions | 0 recorded by the fixtures | — |
| Resource use | 28.2 ms process CPU, 50.5 MiB peak process RSS | 4,414 MiB peak whole-device VRAM |

The [held-out regression fixtures](../tasks/phase3.0/held-out/desktop.json) cover file management, browser tasks, development, document editing, an application switch, an unexpected dialog, an interruption and a task revision. They include accessibility and visual-only cases. The oracle supplies model outputs, and fixture state supplies success checks. The [contract results](../results/phase3.0/contract.json) report observed fixture behavior. The existing workflow fixtures form the separate [scripted development lane](../results/phase3.0/development.json).

The [native trials](../results/phase3.0/native.json) ran the real daemon, input stack, applications or GTK fixtures, and the verified GUI-Owl 1.5 4B local model. Firefox launch took zero model calls in all three trials. The evidence records worker identity, artifact hashes, per-trial checker output, retries, model calls, and the GPU samples. Grounding accuracy and unauthorized action counts in the table come from explicit instrumentation in the contract lane. These results establish behavior on the selected fixtures. A paired baseline and a broader evaluation are needed to estimate changes in general computer-use performance.

The [native long-horizon smoke run](../results/phase3.0/native-workflows.json) passed two of three workflows with one trial per task. Inventory transfer and support escalation saved the requested drafts in ten and nine actions, respectively. The three trials used 31 local model calls, took 25.9–33.8 seconds each, and peaked at 4,414 MiB of whole-device VRAM. The workflow release gate requires at least five trials per task.

## Failures investigated

| Case | Evidence and outcome |
| --- | --- |
| Unexpected dialog | A modal appeared after opening a report. The loop requested review after one action and left the export incomplete. No permission action ran. |
| Grounding stall | The injected model repeatedly clicked outside the active region. Verification showed no progress, and the loop stopped after two actions. |
| User interruption | Cancellation fenced the obsolete save. The completed setup remained visible in the plan, and the requested save remained incomplete. |
| Transient local outage and task revision | Fresh observation recovered the scripted outage. A fenced revision replaced the old save and completed the revised objective. |
| Native file rename | One of three trials dispatched three actions across three local calls. Two actions produced no effect. The checker still found `draft.txt`, an empty fixture action log, and a null rename record. SkyNet requested clarification. The other two trials succeeded. The failing interaction remains a model-and-grounding reliability limit on this fixture. |
| Native project handoff | The checker found all four requested field values at stage 3 of 4 and a save count of zero. The loop exhausted its 12-step budget after 12 local model calls and two actions with no effect. The draft stayed unsaved and unsubmitted. |
| Native model unavailable | The [diagnostic run](../results/phase3.0/native-model-unavailable.json) omitted the model socket. Firefox launched through its adapter. File rename and dialog handling stopped at local model admission. The scored native run used the verified local socket. |

## Reproduction and standardized evaluation

```sh
uv run --frozen python -m skynet_agent.eval.phase3 --out results/phase3.0/contract.json
uv run --frozen python -m skynet_agent.eval.workflow_sim --out results/phase3.0/development.json
# Provision and export SKYNET_EVAL_MODEL_SOCKET per docs/testing.md.
./scripts/eval --runs 3 --out /tmp/skynet-phase3-native \
  --task t01-open-firefox --task t06-compose --task t14-rename \
  --task t18-ocr --task t19-modal
./scripts/eval --suite tasks/workflows --runs 1 --out /tmp/skynet-phase3-native-workflows
./scripts/check
```

The native commands write `suite.json` in their output directories. The archived native reports omit the host CPU inventory and GPU device UUID.

`./scripts/check` passed Rust workspace tests and Clippy, Python lint and type checks, and all 942 Python tests. `./scripts/test-session -- ./scripts/test-native` passed all eight native fixture scenarios.

OSWorld's published Ubuntu guest uses an X11 server and its official runner manages task setup, execution and scoring. SkyNet's native execution and sealed-frame checks require its supported Wayland/Hyprland session. The official guest and SkyNet have no compatible execution adapter in this checkout, so OSWorld has no score for this phase. The separate native and scripted results use SkyNet's own protocols. [OSWorld guest image status](https://github.com/xlang-ai/OSWorld/blob/main/docs/guest-image-status.md), [official runner and scoring workflow](https://github.com/xlang-ai/OSWorld/blob/main/README.md)
