# SkyNet — Roadmap

Phases, deliverables, exit criteria, repo layout, and the risks that decide whether this ships.

Read with [DESIGN.md](DESIGN.md), [PROBLEMS.md](PROBLEMS.md), [EVALUATION.md](EVALUATION.md).

---

## 1. Strategy

**Prove the physical loop before writing the agent.** Almost every failed computer-use project dies in the same place: it builds a beautiful planner loop, then discovers it cannot reliably capture the screen or click a pixel. Phase 0 exists to kill that risk in days, not months.

Order of value:

1. Capture + inject + overlay, measured (Phase 0).
2. Structured action router — the main Linux-specific advantage to validate (Phase 1).
3. Local grounding + a closed loop on 5 tasks (Phase 2).
4. Voice and preemption (Phase 3).
5. Policy, audit, hardening (Phase 4).
6. Eval suite and the public claim (Phase 5).
7. Polish, packaging, other compositors (Phase 6).

Each phase ends with a **demo you can run** and **a number you can quote**. No phase is "done" on vibes.

## 2. Timeline

| Phase | Duration | Theme | Hard exit criterion |
|---|---|---|---|
| 0 | 3–4 days | Physical loop spike | window/monitor frame → overlay → absolute click/type, p95 < 250 ms, measured |
| 1 | 1 week | Daemon + IPC + router | `hyprctl` task completes with 0 model calls |
| 2 | 1.5 weeks | Local models + closed loop | 3 of 5 scripted tasks pass, p50 click loop < 250 ms |
| 3 | 1 week | Voice + preemption | Speak a task; interrupt mid-action; agent stops < 100 ms |
| 4 | 1 week | Safety + hardening | RT-01…RT-17 pass |
| 5 | 1 week | Eval suite + numbers | 20-task suite runs unattended, results committed |
| 6 | ongoing | Polish + ports | Installable, documented, one non-Hyprland backend |

Total to a defensible v0.1: **~7 weeks**. That is an estimate for one focused developer; it assumes Phase 0 does not reveal a protocol blocker.

## 3. Phase 0 — Physical loop spike (3–4 days)

**Question it answers:** can this machine capture the screen, draw on it, and click a pixel accurately — fast enough?

Deliverables:
1. `spike/capture.rs` — focused-window `hyprland_toplevel_export_manager_v1` with `zwlr_screencopy_manager_v1` monitor fallback, shared-memory buffers, damage-driven observations and explicit fresh-frame requests. Save PNG only behind an explicit debug flag.
2. `spike/overlay/` — GTK4 layer-shell window, click-through, draws a circle at a coordinate from argv. Test whether window export excludes it and whether popups are clipped.
3. `spike/inject.rs` — `zwlr_virtual_pointer_v1` absolute movement and `zwp_virtual_keyboard_v1` keys/text. No `uinput` setup is required for the native spike; test `uinput` only as the compatibility fallback.
4. `spike/preempt.*` — prove a compositor/global-shortcut stop path. Evaluate a narrowly permissioned physical-input observer for activity metadata; ordinary Wayland clients must not be assumed to see other clients' input.
5. `spike/bench.sh` — 200 iterations of capture → move → click/type → verify, prints p50/p95/p99; includes window/monitor coordinate tests and unchanged-screen wakeups.
6. `spike/FINDINGS.md` — measured numbers and a go/no-go.

Exit criteria:
| Metric | Target |
|---|---|
| capture-to-buffer, 1080p | p95 < 20 ms |
| click coordinate error, 2 monitors @1.25 | p95 ≤ 2 px |
| click loop, no model | p95 < 250 ms |
| overlay click-through | 50/50 clicks reach the app |
| CPU while sampling at 12 fps | < 8% of one core |
| stuck input after normal exit and `kill -9` | 0/20 each; record cleanup mechanism |
| fresh frame on unchanged screen | completes within action timeout |
| global stop with arbitrary app focused | 20/20 |
| sealed frame mutation/lifetime test | sealing/read-only mapping before publication; mutation fails; delayed-reader leases, reconnect/crash leave no leaked fds |
| Unicode/layout typing matrix | required cases match; failures documented before agent work |

Go/no-go: if native absolute input fails and the `uinput` fallback is unusable, stop and reassess the target platform; the installed Hyprland portal has no RemoteDesktop injection path. If native capture p95 > 40 ms, benchmark portal ScreenCast/PipeWire before continuing.

**Do not** start Phase 1 without these numbers.

## 4. Phase 1 — Daemon, IPC, router (1 week)

Deliverables:
- `daemon/` Rust crate: `skynetd` with capture, context, injector, **authoritative policy gate**, sealed-`memfd` frame transport, IPC server, watchdog, systemd unit.
- `proto/`: versioned JSONL request/response/event schema, observation/target metadata, shared Rust + Python codec; sealed frame descriptors sent with `SCM_RIGHTS`, not inline image data.
- `agent/` Python: session state machine, structured router (first rules: launch app, focus window, workspace switch, media control, lock, user-requested screenshot), proposal validation and policy context.
- `overlay/`: promoted from spike to a real subscriber process.
- `skynet doctor`: preflight for session type, capture/export, native input, model dirs, overlay support; `uinput` checks only for the opt-in fallback.

Exit criteria:
- `skynet do "open firefox on workspace 2"` completes using only `hyprctl`, logged, no model.
- Router handles ≥ 10 intents; each has a unit test.
- Daemon survives 100 connect/disconnect cycles without leaking fds.
- `skynet doctor` on a fresh Arch install names every missing prerequisite.
- Default policy makes unknown-effect raw input confirm-or-deny in every app/mode and rejects arbitrary real-terminal typing. Controlled-session command and fixed-argv `run_program` adapters are tested separately.
- Frame receiver mutation attempts fail; published descriptors are released on disconnect.

## 5. Phase 2 — Local models, closed loop (1.5 weeks)

Deliverables:
- One `llama-server` running Jedi-3B-1080p (Qwen3-VL-4B-Instruct retained as a pinned fallback) with pinned GGUF/mmproj hashes and strict action-schema validation of its native tool-call output.
- A reproducible comparison against a split UI-TARS-2B/ShowUI-2B grounder + planner only if the baseline misses the target; preserve native model prompt/coordinate conventions.
- Frame preprocessing: focused-window/monitor crop, downscale in memory, OCR only if a labelled benchmark proves it necessary.
- Control loop: observe → route → propose → validate → daemon policy → execute → verify.
- Verifier: executable state predicates + fresh screenshot/context diff; retry once; then ask.
- `tasks/`: 5 scripted tasks with fixture apps and end-state assertions.

Exit criteria:
| Metric | Target |
|---|---|
| click loop, complete path | p50 < 250 ms, p95 < 450 ms (hypothesis to test) |
| model decision | p50 < 1.5 s; baseline and alternative reported separately |
| total VRAM high-water | < 5.5 GB including projector/KV/runtime, no OOM over 30 min |
| baseline vs alternative | fit < 5.5 GB; ≥5 runs; non-inferiority: upper95(relative p95 Δ)<+10%, lower95(success Δ)>−5 points; require superiority on one axis; else baseline |
| 5-task suite | ≥ 3 pass without human help |

## 6. Phase 3 — Voice and preemption (1 week)

Deliverables:
- Push-to-talk with `whisper.cpp` (or `faster-whisper`) — default mode.
- Optional VAD mode with wake phrase, visible indicator, mute during TTS.
- Piper TTS; echo control.
- Barge-in: speaking while acting cancels the current batch.
- Preemption protocol: trusted global-stop event, or the Phase 0-approved activity observer, raises `user.activity`; agent cancels, queued actions drop, drags release.
- Resume semantics: agent may resume the pointer only after 500 ms of user idle **and** the plan is still valid.

Exit criteria:
- Spoken task starts acting < 800 ms after the utterance ends (PTT release).
- Interrupt latency < 100 ms from keypress to last injected event.
- 30-minute session with a podcast playing: 0 self-triggered actions (VAD mode).
- No echo loop with TTS on.

## 7. Phase 4 — Safety and hardening (1 week)

Deliverables:
- Complete the daemon-authoritative policy engine introduced in Phase 1 with the default deny/confirm lists from [SAFETY.md](SAFETY.md).
- Confirmation card UI with concrete targets, 20 s timeout, no default-yes.
- Secret detection and handoff.
- Audit log JSONL + `skynet log` viewer.
- Native-only systemd sandboxing and socket `SO_PEERCRED` check. No udev rule or privileged fallback helper is shipped before a separate design/review.
- Guaranteed global compositor shortcut, CLI stop, watchdog and release-all. Bare `Esc`×2 only if a tested non-invasive key observer exists; no bare-`Esc` binding that steals application input.
- Red-team suite RT-01…RT-17 automated in `tests/security/`.

Exit criteria: all 17 RT tests pass; `kill -9` fuzz (50 trials) leaves no stuck input.

## 8. Phase 5 — Evaluation and claims (1 week)

Deliverables:
- 20-task suite (see [EVALUATION.md](EVALUATION.md)) with fixtures and golden runs.
- Harness runner: headless/nested Hyprland, per-task isolation, result JSON.
- `RESULTS.md` committed with measured tables and confidence intervals.
- A Skydive comparison that is honest about what is and is not comparable.

Exit criteria:
- Suite runs unattended end to end, flake rate < 5% over 5 runs.
- ≥ 70% task success in `local` mode.
- Every headline claim in the README has a number in `RESULTS.md` behind it.

## 9. Phase 6 — Polish and ports (ongoing)

- Installer (`PKGBUILD` or a signed install script), first-run wizard.
- Multi-monitor matrix, hotplug, rotation, fractional scale.
- Second capture backend (portal) and second injection backend (libei) for portability.
- Optional cloud planner with per-session consent and visible badge.
- Docs: user guide, troubleshooting, architecture diagrams.
- Community: issue templates, `skynet doctor --report` for bug reports.

## 10. Repo layout

```
SkyNet/
├── README.md
├── DESIGN.md
├── PROBLEMS.md
├── MODEL.md
├── SAFETY.md
├── ROADMAP.md
├── EVALUATION.md
├── ADR-0001.md
├── SKYDIVE-RESEARCH.md
├── RESULTS.md              # written in Phase 5, updated per release
├── daemon/                 # Rust: skynetd
│   ├── src/capture/        # toplevel export, wlr-screencopy, portal later
│   ├── src/inject/         # virtual-pointer/keyboard, optional uinput
│   ├── src/context/        # hyprctl, logind, target geometry
│   ├── src/policy/         # final validation, policy, confirmations
│   ├── src/frames/         # sealed memfd, latest-wins transport
│   └── src/watchdog.rs
├── agent/                  # Python: loop, router, policy, model clients
│   ├── skynet_agent/router/
│   ├── skynet_agent/policy/
│   ├── skynet_agent/models/
│   └── skynet_agent/verify/
├── overlay/                # GTK4 layer-shell
├── proto/                  # shared schema + generated grammar
├── config/                 # example config, systemd units, optional fallback udev rule
├── tasks/                  # eval definitions, fixtures, golden runs
├── tests/security/         # RT-01…RT-17
├── spike/                  # Phase 0, kept for reference
└── scripts/                # setup, model lock, bench
```

## 11. Milestones and demos

| Milestone | Demo |
|---|---|
| M0 | Terminal command clicks a button in Firefox at an exact pixel, on video, with timing overlay |
| M1 | "Open Firefox on workspace 2 and focus it" — no model, with measured latency |
| M2 | "Click the Compose button and type a draft" — local model, human watches |
| M3 | Speak the task, stop through the global shortcut; demonstrate mouse/keyboard activity interruption only if its observer passed Phase 0 |
| M4 | Attempt to make it delete the home folder on camera; it refuses or asks |
| M5 | 20-task suite runs; results table published |
| M6 | Install on a second machine with `skynet doctor` and one command |

## 12. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Hyprland drops capture or native virtual-input protocols | medium | high | portal capture; optional uinput; libei only on compositors supporting RemoteDesktop; feature detection |
| Native input is insufficient for layout/monitor cases | medium | high | optional narrowly scoped uinput fallback; portal/libei only on supported compositors |
| Single or split models exceed 6 GB VRAM | medium | medium | measure total memory; reduce context/resolution or use a smaller model before splitting |
| Local model accuracy too low for real tasks | high | medium | structured-first router; verification; ask instead of guess; cloud escalation opt-in |
| Prompt injection defeats the model | high (for the model) | low (for the system) | policy gate is the boundary; deny list; no shell |
| Confirmation fatigue makes safety theatre | medium | medium | concrete targets, one at a time, no bulk approve; strict mode |
| Scope creep into "full autonomous OS agent" | high | high | non-goals in README; phase gates; budgets |
| Testing GUI agents is flaky | high | medium | fixture apps, end-state assertions, nested compositor, flake budget |
| Wayland protocol churn across compositors | medium | medium | Hyprland-first, document the contract, CI matrix on stable + latest |

## 13. Definition of done (v0.1)

- Installs on Arch + Hyprland with one documented procedure.
- `skynet doctor` is green on a fresh install after following its own instructions.
- 20-task suite ≥ 70% local, with results committed.
- All 17 red-team tests pass.
- No routine application-created frame files in `local` mode (verified by `strace`/file audit); user-requested screenshots and synthetic, opt-in debug goldens are explicitly separate. Packet capture verifies network egress, not disk writes. Swap/core-dump exposure is mitigated and tested separately; it is not claimed absent by `memfd` alone.
- Kill switch verified under crash, lock, and mid-drag conditions.
- README claims map 1:1 to numbers in `RESULTS.md`.

## 14. Explicitly out of scope for v0.1

- Windows, macOS, GNOME, KDE.
- Multi-user or remote operation.
- Autonomous long-running background work.
- Training or fine-tuning a model.
- A plugin system or marketplace.
- Matching GPT-6.1 Terra on long-horizon reasoning.
