# SkyNet

**A local-first, structured-first desktop agent for Arch Linux + Hyprland.**

SkyNet is a prototype for operating desktop apps through structured actions and visual input. The design prioritizes local models, user confirmation for sensitive actions and sealed frame transport. See [the implementation plan](IMPLEMENTATION.md) for open safety and deployment gates.

## Measured results

The [local fixture evaluation](RESULTS.md#local-fixture-evaluation) lists every task, unavailable prerequisites, required approvals and failed end-state checks. The release gate remains blocked.

- [Click-loop and model latency](RESULTS.md#click-loop-latency-full-loop-vs-model-only) have different measurement boundaries.
- [Grounding results](RESULTS.md#grounding-model-decision-only-not-full-click-loop) cover synthetic Firefox pages. Personal-app grounding remains unmeasured.
- [Model selection](RESULTS.md#model-alternative-decision-modelmd-rules) uses the historical paired comparison and documents its limitations.

## Documents

| File | What it covers |
|---|---|
| [DESIGN.md](DESIGN.md) | What we are building, the architecture, processes, IPC, action schema, coordinates, control loop, config |
| [PROBLEMS.md](PROBLEMS.md) | The hard problems on Wayland/Arch and exactly how each is handled |
| [MODEL.md](MODEL.md) | Single-model baseline, split-model alternative, VRAM budget, serving, evaluation |
| [SAFETY.md](SAFETY.md) | Threat model, policy engine, confirmations, prompt injection, privacy, kill switch |
| [ROADMAP.md](ROADMAP.md) | Phases, deliverables, exit criteria, repo layout, risks |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | Step-by-step build plan, exact files/interfaces, TDD, isolation, benchmarks and packaging |
| [EVALUATION.md](EVALUATION.md) | Metrics, 20-task suite, how we prove it is better than Skydive |
| [ADR-0001.md](ADR-0001.md) | The architecture decision record and rejected alternatives |
| [SKYDIVE-RESEARCH.md](SKYDIVE-RESEARCH.md) | Condensed research notes on Skydive, sources, and what we copy or reject |

Deeper research lives in Serena memory: `.serena/memories/skydive/*.md`.

## Target environment

The target is Arch Linux with Wayland and Hyprland. See [the nested benchmark](RESULTS.md#phase-0-nested-fixture-physical-loop-benchmark) for the measured setup and [the installation runbook](docs/security.md#disposable-vm-runbook) for outstanding deployment checks.

## Non-goals (v1)

- Cross-platform. Hyprland first; other compositors later.
- Fully autonomous long-running work. This is a co-pilot you watch.
- Cloud-only operation. Cloud is opt-in per session.
- Replacing your shell, editor, or automation tools. It drives them.
