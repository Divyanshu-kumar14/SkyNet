# SkyNet live computer-use plan

Research and repository assessment, 2026-12-27.

## Product goal

An MIT-licensed, local-first desktop agent that lets an Arch Linux/Hyprland
user control the current desktop with text and voice, observe task progress,
revise a goal while it is running, and take control immediately. The desktop
experience should feel continuous across applications. The supported local
model and personal computer's hardware define the achievable speed and accuracy.

## Research

- OpenAI's Skydive combines spoken and typed requests with live computer
  actions, user intervention and review of consequential operations. OpenAI
  reports 17× and 26× faster action responses on its two speed tiers relative
  to its previous interface using the same model, and approximately 2 minutes
  per OSWorld 2.1 task compared with 11 minutes previously. These are vendor
  measurements with GPT-6.1 Terra. [Product announcement](https://openai.com/index/meet-skydive/)
- OpenAI describes a synchronous, two-stage monitoring system operating on
  computer-use data. SkyNet's native execution gate and independent stop
  supervisor provide a foundation for rapid actions with local enforcement.
  [System card](https://deploymentsafety.openai.com/gpt-6-1-terra/introducing-skydive)
- UI-TARS research supports training GUI-specific vision models on screenshot
  grounding and multi-step action trajectories. Keep the measured, pinned
  GUI-Owl 1.5 4B model as the initial baseline. Compare other open-weight GUI
  models only on the same screenshots, prompts, action schema and device
  memory budget. [UI-TARS paper](https://arxiv.org/abs/2501.12326),
  [UI-TARS source](https://github.com/bytedance/UI-TARS)
- The independent OpenSkydive project proposes a local model backend, Rust
  runtime and platform-specific adapters, with a smaller model for quick tasks.
  Its README describes an early prototype with a planned macOS-first rollout.
  This provides a useful design reference alongside SkyNet's already implemented
  Hyprland backend. [OpenSkydive](https://github.com/openskydive/skydive)
- OSWorld evaluates actual end states in desktop software. Use that approach
  for independent outcome checks in daily-use workflows and eventually an
  official benchmark adapter. Its standard Ubuntu desktop environment differs
  from SkyNet's Hyprland backend. [OSWorld paper](https://arxiv.org/abs/2404.07972),
  [official runner](https://github.com/xlang-ai/OSWorld)

## Current diagnosis

SkyNet already has native Wayland capture and input, sealed frame transport,
deterministic adapters, an AT-SPI path, a local VLM, task revision fencing,
an independent emergency stop, streaming ASR and a GTK desktop panel. Retain
these components and the existing approval boundary.

The [Phase 3.2 qualification](release-qualification.md) found a package-upgrade
startup failure, incomplete security coverage and a missing eight-hour system
soak. The startup parser repair is present in commit `122d8a9`; packaged
upgrade verification remains due. Qualification also reported 18/18 executed
legacy fixtures, two skipped VM cases, 2/3 native workflows, and a 66.7% task
success rate on a scripted held-out suite. The earlier
[Phase 3.0 report](phase-3.0-report.md) records a flaky rename and an exhausted
12-step project handoff. These failures indicate a gap in multi-step
reliability, beyond passing individual control fixtures.

At the interaction layer, the unified text router previously routed most
ordinary desktop instructions to chat. Its GTK client could submit tasks
while the panel still held focus. Voice requests required typed review even
when the user had enabled streaming recognition. These entry-point failures
can prevent useful action before the vision model has even been called.

The initial changes in this checkout address those paths. Natural desktop
imperatives and polite action requests reach the existing router, the panel
prepares a normalized instruction and unmaps before submission, and optional
wake-qualified spoken review supports hands-free task submission, revisions
and cancellation. Final task execution continues through the daemon policy.
Local-model downtime no longer disables structured input in the unified bar.

## Target architecture

```mermaid
flowchart LR
    U[Typed instruction / streaming microphone] --> I[Intent and review]
    I --> C[Session task supervisor]
    C --> P[Desktop context / latest frame]
    P --> A[Structured controls or local GUI model]
    A --> G[Daemon policy and generation fence]
    G --> X[Wayland input and trusted adapters]
    X --> V[Fresh observation and outcome verification]
    V --> C
    C --> UI[Live status and revision controls]
    S[Independent stop] --> G
```

The fast path should resolve known adapters and unique accessible controls
without inference. Visual tasks should retain the recent screen and compact
action history and decide the next action using a fresh observation. Use model
admission and cancellation to prevent stale inferences from becoming actions.
Every mutation remains bound to the session, generation, target and current
frame. Reporting verified progress separately from attempted progress gives the
operator a reliable view of task completion.

## Milestones and acceptance gates

| Milestone | Implementation work | Acceptance evidence |
| --- | --- | --- |
| 1. Restore daily-use entry points | Unified routing, panel focus handoff, hands-free review and voice steering. Validate the packaged startup fix and clear failure states. | Router/voice/service tests; isolated native panel workspace switch with and without a model; package upgrade and rollback. |
| 2. Reliable general GUI work | Capture timing traces for failed real tasks; improve grounding, menu/modal recovery, action-history feedback and end-state verification. Revisit the fixed 12-action budget using bounded checkpointed plans and explicit task-wide time/action caps. | Five repetitions each for file rename, browser search, form filling, multi-app handoff and document tasks; independently score final state. Target at least 90% across an initial 20-task daily-use suite, zero unauthorized mutations. |
| 3. Responsive interaction | Profile screenshot preparation, model queue delay, first token, action dispatch, app settling and verification separately. Evaluate existing model profiles and candidate GUI models on the laptop's 6 GB VRAM budget. Stream tentative intent and prepare read-only context while speech is ongoing. Allow final instructions to supersede queued work through existing generation fences. | Paired baseline and candidate runs on the same hardware. Targets include p95 under 250 ms for structured actions, p95 under 1.5 s from fresh frame to a grounded visual decision, and p95 under 500 ms to fence a cancelled action. Publish latency distributions and success counts. |
| 4. Live desktop experience | Maintain an explicit listening session across panel hide/show; surface task progress, pointer targets, blocking approvals and pause/resume/revise controls. Integrate safe physical-input preemption via a supported compositor mechanism and test voice barge-in with real audio. | Native audio-device and echo tests, real task revision during inference, and independent stop/override trials. Verify teardown, microphone lease and stale-generation behavior. |
| 5. Open-source qualification | Resolve the repeated independent-input security timeout, dependency advisory and incomplete privacy tests. Run isolated package, native, long-workflow and eight-hour mixed workload tests. Add a separate OSWorld-compatible execution adapter if the benchmark guest remains incompatible. | Reproducible package install/upgrade/rollback, resource and latency evidence, zero unauthorized actions, release gate passed. Publish source, model hashes/licenses, full test conditions and honest benchmark results. |

The latency and task-success numbers in the milestone table are proposed
engineering targets. They require new measurements. The existing RTX 3050
baseline in [RESULTS.md](../RESULTS.md) and [README.md](../README.md) establishes
the comparison point for the local model. The official Skydive speedup is a
different product's benchmark and is not a measured SkyNet result.

### Phase 2 execution plan

1. Reproduce the inventory wizard failure and collect the redacted action
   sequence alongside the independent final state and stage timings.
2. Fix the shared grounding or progress-feedback path identified by the
   failure. Reuse available accessibility data and preserve existing policy,
   action limits, deadlines and fresh-observation checks.
3. Run focused unit and scripted workflow checks, then repeat all three
   native workflows five times. Require at least four successes per task,
   independent approvals and zero manual rescues for the workflow gate.
4. Exercise existing rename, search, and form fixtures as regressions. Record
   the measured success and latency against the initial live results, then
   identify the remaining coverage needed for the broader daily-use target.

The inventory diagnostic repeats passed 3/3, each with ten executed actions.
Their action traces exposed unnecessary navigation and input-focus clicks.
The first tested candidate retained earlier-page model action descriptions;
it passed the other two workflows in nine actions each, but inventory stalled
on repeated Next clicks. That candidate was discarded. The current change
strengthens current-page field guidance and removes free-form model action
descriptions after ineffective actions, keeping the observed no-state-change
history, pointer state and repeat-suppression limit. Isolated workflow reports
now include a projection of their existing redacted audit records for action
type, coordinates and policy outcome, without copying typed values or screen
contents into the trace.

Five rounds with the visual model path passed 11/15 trials (inventory 3/5,
support 5/5, project 3/5). The failed trials stalled on the last text field.
Phase 2 therefore adds an accessibility-based controller for explicit named
one-field-per-page draft instructions. It verifies a unique current control,
each selection or text entry, each next page, all values in the review and
the final saved state. It uses the existing action dispatch and approval
policy. Unknown initial layouts use the existing visual path; an unexpected
transition after execution starts stops for user input. The controller is
limited to accessible layouts matching this instruction and review format.

Example instruction (with the corresponding form open):

> In the booking wizard, select Region "West", enter Notes "Window seat".
> Continue through each page, review the entries and click Save as draft.
> Do not submit.

The first native inventory trial using this controller passed in 7.3 seconds
with seven actions, seven independent confirmations and zero model calls.
The subsequent five-round native evaluation passed the workflow gate:

| Metric | Visual path | Accessibility controller |
| --- | ---: | ---: |
| Successful trials | 11/15 | 15/15 |
| Median task duration | 29.1 s | 7.7 s |
| Total executed actions | 148 | 115 |
| Total model calls | 148 | 0 |
| Manual rescues | 0 | 0 |

All three workflows passed 5/5 independently, with 115 confirmations from the
independent test actor. These are isolated GTK fixtures, with explicitly
specified field labels and an accessible review. Broader application and
open-ended instruction reliability still requires live evaluation.

The five isolated daily-task regressions passed (draft, form, rename, search
and modal), with zero manual rescues. The full `./scripts/check` passed,
including Rust checks, Python lint and types, and 953 Python tests. Phase 2's
fixture gate is complete. Phase 3 should profile broader visual actions and
compare models on actual applications before changing the default profile.

## Phase 3 — Responsive interaction

The execution plan is to profile the current model and desktop action path,
compare response formats on matched cases, keep only improvements that preserve
task success and action cost, and verify cancellation and voice previews.

### Model selection

The repository's 100-screen Firefox grounding evaluations predate Phase 3
and provide a starting point for model selection.

| Locked model | Full-screen hits | Crop hits | Decision p95 |
| --- | ---: | ---: | ---: |
| GUI-Owl 1.5 4B, 704 image tokens | 200/200 | 98/100 | 1,841 ms |
| Jedi 3B, 704 image tokens | 195/200 | 92/100 | 1,478 ms |
| Qwen3-VL 4B | 149/200 | 59/100 | 3,617 ms |

Source reports are `results/grounding-gui-owl-1.5-4b-firefox100-t704.json`,
`results/grounding-jedi-firefox100-t704.json`, and
`results/grounding-qwen3-vl-firefox100.json`. GUI-Owl remains the default because
it has the strongest measured grounding accuracy. Its weights are the only
ones present in the local model directory on the RTX 3050 6 GB laptop.
Before evaluation the GPU reported 4,414 MiB in use with the local endpoint
healthy. This measurement covers the entire device at that moment.

### Response latency experiments

The paired baseline used three runs each of scroll, drag, rename, OCR and modal
tasks. All 15 passed. The nine visual trials used 12 model requests and 617
completion tokens. Mean per-request preparation was 34 ms, admission wait
1 ms, server prompt processing 575 ms, generation 1,019 ms, and complete
transport 1,657 ms. These numeric stages overlap with transport. The six
structured trial perception-to-action p95 values ranged from 163 to 247 ms.

Removing action descriptions from every visual plan reduced mean request time
to 1,278 ms and completion tokens per request from 51.4 to 33.1. All 15 tasks
passed, but the visual trials required 21 requests and actions instead of 12.
The median visual-task duration increased from 2.56 to 6.46 seconds. A second
experiment requesting descriptions of two to six words passed nine visual
trials, but increased requests and actions to 15. Both broad changes were
rejected.

The retained optimization applies to the first visual plan for an explicit
single-button instruction such as `Click the "New tab" button.` It uses the
existing single-button matcher and returns a single grammar-constrained tool
call; the response parser enforces the same action limit. If another decision
is needed, action history restores the normal response format. Multi-step and
ambiguous instructions retain the existing model prompt.

The existing labelled eight-screen diagnostic workload was used for streaming
first-content measurements. Five button targets were selected, with exact
button-name instructions, and measured twice per treatment with alternating
order on the same endpoint. Both treatments hit all ten targets.

| Single-button decision | Original action description | First tool call |
| --- | ---: | ---: |
| Median complete response | 1,614 ms | 1,249 ms |
| p95 complete response | 1,835 ms | 1,271 ms |
| p95 first delivered content | 790 ms | 551 ms |
| Median generated tokens | 51 | 34 |
| Valid grounded clicks | 10/10 | 10/10 |

These timings measure model decisions in a streaming diagnostic. Production
requests retain bounded non-streaming validation. First-content figures
diagnose the streaming transport separately. The
single-button sample is small and does not establish the broader visual p95
target. The model's loaded weight hash was unavailable from the running socket.

### Interaction and verification

Voice partials now show a tentative locally classified intent. Classification
uses the already loaded router, without starting an IPC request or desktop
action. Final transcripts still go through the existing confirmation and
generation-fenced modification paths. A speculative desktop capture was not
introduced because screenshot freshness is already enforced at execution, and
measured client preparation was a small fraction of the visual decision cost.

Live task results now expose application settling separately from verification,
using the sum of the existing post-mutation wait and settling-poll timings.
Missing measurements remain absent. This makes app transitions visible in the
same stage latency summaries as capture, model, dispatch and verification.

The final matched desktop regression passed 15/15 trials with zero manual
rescues, 33 executed actions and 12 model requests, matching the baseline
action and request counts. The median visual-task latency was 2.66 seconds
(baseline 2.56 seconds). The structured trials' maximum per-trial
perception-to-action p95 was 233 ms. Visual model p95 values ranged from
1,546 to 1,885 ms, so the general 1.5-second visual target remains open.
Across all final trials, dispatch p95 ranged from 60 to 94 ms, capture p95
from 21 to 395 ms, and application-settling p95 from 200 to 1,043 ms. These
are ranges of per-trial percentiles, not percentiles pooled across actions.

Five live model cancellation probes each blocked subsequent execution,
completed backend response draining, and admitted a successful follow-up.
Supervisor cancellation acknowledgement p95 was 1.26 ms, worker quiescence
p95 was 2.78 ms, and backend drain p95 was 1,006 ms. The supervisor guard
prevents a cancelled decision from executing while the backend finishes.
Daemon input events are measured by the independent stop harness below.

The independent two-monitor stop harness also passed, including 20/20 global
stops and 20/20 clean input trials for normal exit and each SIGKILL scenario.
Interrupt-to-last-event times were 8.37 ms for typing, 10.12 ms for a held
modifier and 11.94 ms for a drag. The test used isolated synthetic input;
physical input provenance and real microphone interruption remain unqualified.

The locked `./scripts/check` passed, including Rust tests and lint, Python
lint, formatting and type checks, and all 955 Python tests. `git diff --check`
also passed.

Reproduce the isolated desktop subset with the existing eval harness:

```sh
SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" \
SKYNET_EVAL_BUILD_PROFILE=debug ./scripts/eval --suite tasks \
  --task t09-scroll --task t10-drag --task t14-rename --task t18-ocr \
  --task t19-modal --runs 3 --out /tmp/skynet-phase3-final
uv run --frozen python scripts/test-live-model-cancel \
  --socket "$XDG_RUNTIME_DIR/skynet/llama.sock"
./scripts/test-session --timeout 400 -- ./scripts/test-stop
```

The Phase 3 fixture latency work is complete for the tested subset. Remaining
qualification includes a freshly pinned cross-model comparison on real
applications, a larger single-button grounding dataset, and bringing general
visual decisions below the target while maintaining end-to-end task success.

## Phase 4 — Live desktop experience

The assistant now keeps an explicitly started microphone session alive when
the main panel hides. A compact `skynet-listening` layer shows the microphone
state and current task phase, including pending approval. It has keyboard
mode `None`, with controls to reopen the assistant, mute capture, or request
emergency stop. The main panel retains its existing focus handoff before
task submission. Muting closes the worker's stdin lease, and the indicator
disappears when the worker exits. An old transcript or stop signal cannot
carry over into the next microphone session.

The desktop microphone recognizes an exact final "SkyNet emergency stop"
command (also accepting the two-word ASR spelling "sky net"). It forwards
only that safety command to the existing stop path. Other transcripts remain
available for explicit review in the panel. Active planned task rows expose
their plan revision and a Revise button that replaces remaining steps with
the instruction field's contents. The runtime validates the displayed
revision and fences the previous execution generation before continuing.
Pause holds a queued plan immediately or lets the running step finish. A
paused task releases the desktop for other work and can be revised, cancelled,
or resumed. Resume uses a fresh generation for remaining steps and excludes
time spent paused from the existing execution budget. A failed current step
still ends the task. The emergency stop shortcut remains the immediate override.

The daemon checks pointer paths against the live assistant and listening
controls before approving input and again during dispatch. Pointer paths that
hit those controls are denied. The daemon's point and circle annotations are
click-through, and approvals use their own surface.

### Verification

| Check | Result |
| --- | --- |
| Locked Rust/Python checks | Passed, 957 Python tests |
| Native GTK/Hyprland desktop, local model forwarded | Passed; first frame 351.9 ms, streamed text and independent shortcut verified |
| Native microphone worker fixture | Passed hide/show, visible indicator, explicit mute, process exit and wake-qualified stop lease release |
| Native GUI revision | Passed; clicking Revise replaced the selected task's remaining step and advanced its generation |
| Native GUI pause and resume | Passed; first step completed, plan held at the boundary, Resume unmapped the panel and ran the next step under a fresh generation |
| Listening bar pointer protection | A native daemon proposal over the fullscreen listening bar was denied. Direct compositor input still clicked Mute and released the lease. Rust tests also covered drag paths and output offsets. |
| Live llama-server plan revision | Passed; revision acknowledged in 0.21 ms, old worker quiesced in 0.79 ms, revision 2 completed in 1.50 s, subsequent model request healthy |
| Private PipeWire synthetic speech | Real local ASR returned a final in 2.62 s; microphone worker exited in 113.9 ms after lease release |
| Private PipeWire full-duplex interruption | TTS interrupted in 357.2 ms after synthetic playback started, zero pre-injection interruptions, overruns or playback errors in that run |
| Private PipeWire speaker loopback | TTS interrupted in 359.6 ms with a 50 ms virtual echo loop, zero pre-injection interruptions, overruns or playback errors in that run |
| Exact emergency-stop recognition using synthetic audio | Failed on the tested synthetic voices, including the AEC capture; exact text routing and native stop propagation passed separately |

Run the focused checks on the provisioned local machine.

```sh
./scripts/check
SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" \
  ./scripts/test-session --timeout 230 -- ./scripts/test-desktop 3
./scripts/test-session --timeout 120 -- ./scripts/test-desktop --voice-stop
./scripts/test-session --timeout 120 -- ./scripts/test-desktop --revision
./scripts/test-session --timeout 120 -- ./scripts/test-desktop --pause
./scripts/test-session --timeout 120 -- ./scripts/test-desktop --pointer-guard
uv run --frozen python scripts/test-live-model-cancel --revise
uv run --frozen python scripts/test-live-audio --voice en --amplitude 120
uv run --frozen python scripts/test-live-audio --voice en --amplitude 120 --echo-loopback
uv run --frozen python scripts/test-live-audio --voice en --amplitude 120 --refine
```

The live model check uses a synthetic screenshot and the real daemon-independent
model transport, with no application input or daemon fence acknowledgement.
The audio harness provisions and removes private virtual devices, and exits
nonzero if recognition or barge-in fails. It exercises the real PipeWire,
streaming decoder and echo-cancellation path with synthetic speech. Physical
microphone, acoustic speaker feedback and reliable exact spoken stop recognition
remain release gates. The native voice-stop scenario uses a synthetic worker
event to prove the stop and lease path independently of ASR accuracy.

To try the optional desktop refinement, install the pinned Whisper model with
`./scripts/fetch-voice-model --yes` and start a fresh assistant process with
`SKYNET_DESKTOP_VOICE_REFINE=1 skynet-overlay --assistant`. Zipformer still
provides live partials. Local Whisper provides the final text, which must match
the same exact wake phrase and stop command. In a virtual microphone trial,
Zipformer heard “emergency's top”. Whisper recovered the exact stop phrase on
the desktop path, adding about 0.6 seconds to the final transcript. In the
full-duplex AEC path the decode still missed the wake phrase, with and without
virtual speaker feedback. The desktop default remains streaming-only while
physical audio trials are pending.

### Remaining Phase 4 work

1. Qualify the refined spoken stop phrase with real speech and headset/speaker
   feedback. Measure whether the wake phrase survives the echo-cancellation
   and speech-onset stages before changing recognition thresholds.
2. Qualify pointer action targeting with the listening bar on a physical
   multi-output setup, including mixed scales.
3. Retain the independent compositor stop shortcut. Hyprland global shortcuts
   support this control path. General physical-input preemption needs reliable
   input provenance. The Wayland idle notification protocol reports activity
   without a per-event physical-versus-injected source.
   The native shortcut tests use isolated virtual keyboard input. The
   compositor's physical input path still requires direct device trials.
   [Hyprland global shortcuts](https://wiki.hypr.land/configuring/core/binds/globals/),
   [Wayland idle notification protocol](https://wayland.app/protocols/ext-idle-notify-v1).

## Phase 5 — Release qualification

The baseline and outstanding release gates are in the prior qualification
report. [Release qualification](release-qualification.md).

The 0.1.1 verification is tracked in the [Phase 3.3 stabilization baseline](phase-3.3-baseline.md).

- Build both Arch archives and verify the packaged lockfiles and example YAML
  byte-for-byte. The offline package smoke test passed. An egress-disabled
  Arch guest installed the candidate over `69aac6c`, preserved the YAML, and
  started the installed daemon and local agent. Rollback restored the prior
  daemon bytes and service startup. Uninstall preserved user configuration.
  Both archives identify as `0.1.0-1`, so a version-increment migration remains
  to be checked.
- Run the native smoke and lifecycle suites. The native smoke passed all eight
  fixture scenarios. The lifecycle descriptor check samples counts inside the
  hardened daemon through the private control socket in isolated test mode.
  The independent keyboard probe requires a fresh lowercase edit after
  release. Two release-daemon runs each passed 50 forced-kill trials with zero
  stuck input and 100 connection cycles with zero descriptor growth. Neither
  run produced routine image files. A concurrent recheck hit a GTK confirmation
  timeout. The serial repeat passed with the same input and descriptor counts.
- The workspace check, portability fixtures, and desktop UI smoke passed. The
  agent-service gate was intermittent. The stock runs hit a screencopy timeout
  and failed to reach approval on fixture actions. A run with additional
  assertion output passed. The serial stock run returned `stale_target` before
  executing the fixture draft action.
- The OSV recheck matched the same four advisories across 200 locked package
  versions. The Pillow 13.0.0 advisory lists no patched version. The other
  three matches are RustSec notices for unmaintained D-Bus components.
  [GitHub advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9).
- Repeat the long workflows with the pinned model, then run the full eight-hour
  workload on an isolated GPU and audio seat. The 30-second synthetic agent
  workload completed 2,640 submissions with clean shutdown and zero unresolved
  producers. Deployed privacy checks require the full seat and instrumentation.
- Recheck the snapshot benchmark guest before adding a separate OSWorld adapter.
  The last guest could not create a usable Wayland output.
  [Guest diagnosis](../results/batch22b/commands.md#disposable-kvm-vm-lane-diagnosis-t03-wifi-fixture-t04-volume-fixture).

```sh
./scripts/test-package
./scripts/test-session -- ./scripts/test-native
./scripts/test-session --timeout 360 -- /usr/bin/env \
  SKYNETD_BIN="$PWD/target/release/skynetd" ./scripts/test-lifecycle
uv run --frozen python scripts/qualify-runtime --seconds 30 --out /tmp/skynet-phase5-runtime.json
```

## Development and verification

```sh
./scripts/check
./scripts/test-session -- ./scripts/test-native
./scripts/test-session --timeout 230 -- ./scripts/test-desktop 3
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/skynet-live-workflows
```

Use the isolated GPU and audio setup specified in [testing.md](testing.md) for
real model and microphone claims. Keep the existing local-first defaults and
the independent confirmation and stop paths during every milestone.

## Verification on this checkout

- The locked Rust and Python checks passed, including 950 Python tests.
- All eight isolated native fixture scenarios passed.
- The isolated Hyprland desktop test passed with and without a local model
  endpoint. It verified a natural-language workspace switch, panel dismissal,
  the compositor's final workspace, and the independent emergency stop. The
  model-enabled run also verified streamed text replies.
- One isolated live workflow run passed support case and project handoff.
  Inventory transfer reached its third page with the correct item and
  destination, then exhausted its 12-step budget before entering the reference
  and saving. The independent checker reported 2/3 successes, zero manual
  rescues and a failed workflow gate. Total task durations were 29–35 seconds.
  Across the three trials, per-task p95 perception-to-action was 2.07–2.59
  seconds, including model p95 of 1.95–2.42 seconds and dispatch p95 of
  70–81 milliseconds. Model inference is the largest measured component of
  the visual decision path in these runs.
  The configured model profile was `gui-owl-1.5-4b-instruct`; the running
  endpoint's loaded model hash was unavailable, so this is a development result.

Real microphone testing, broad repeated workflow evaluation, package
upgrade/rollback qualification, and the eight-hour soak are still pending.
