# SkyNet

[![CI](https://github.com/Divyanshu-kumar14/SkyNet/actions/workflows/fast.yml/badge.svg)](https://github.com/Divyanshu-kumar14/SkyNet/actions/workflows/fast.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Arch%20Linux%20%C2%B7%20Hyprland%200.57.2-1793D1)
![Rust](https://img.shields.io/badge/rust-1.100.1-orange)
![Python](https://img.shields.io/badge/python-3.14-3776AB)

Local-first desktop agent for Arch Linux and Hyprland, with the goal of live,
voice-driven computer use in the spirit of Skydive. SkyNet accepts typed and
spoken instructions, routes known tasks through
structured adapters and AT-SPI controls before consulting a local
vision-language model, and executes input through a native Wayland daemon that
policy-checks every action immediately before dispatch.

See the [live computer-use plan](docs/live-computer-use.md) for research,
current limitations and the path to a qualified release.

## Architecture

Three core SkyNet user-session processes (plus `llama-server` for local visual
mode, and optional `skynet-stop` / `skynet-cloud-broker`) communicate over
versioned JSONL IPC at `$XDG_RUNTIME_DIR/skynet/daemon.sock`. Frames stay in
memory and cross the socket as sealed, read-only `memfd` descriptors rather than
inline base64 or per-frame PNG files.

```mermaid
flowchart LR
    CLI["skynet CLI"] --> Agent["skynet-agent (Python)"]
    Agent -->|"JSONL IPC + sealed memfd"| Daemon["skynetd (Rust)"]
    Daemon --> Hyprland["Hyprland (Wayland)"]
    Daemon --> Overlay["skynet-overlay (GTK4)"]
    Agent -->|"Unix socket (private netns)"| Llama["llama-server (C++)"]
    Agent -.->|"opt-in per session"| Cloud["skynet-cloud-broker"]
    Stop["skynet-stop"] -.->|"dedicated stop socket"| Daemon
```

| Process | Language | Responsibility |
|---|---|---|
| `skynet-agent` | Python | Session state machine, structured router, AT-SPI control path, local VLM client, proposal validation, post-action verification, audit log |
| `skynetd` | Rust | Window/monitor capture, Hyprland context, native virtual input, sealed `memfd` frame transport, execution-time policy gate, input release on failure |
| `skynet-overlay` | Rust / GTK4 | Click-through pointer and annotation layer; approvals render on a separate non-click-through surface |
| `llama-server` | C++ | Pinned local VLM (`GUI-Owl-1.5-4B-Instruct` by default in [`config/models.lock`](config/models.lock)), isolated in a private network namespace over a Unix socket |

Known desktop operations (launching apps, focusing windows, switching
workspaces, media control) use structured adapters with zero model calls.
Accessible forms, lists, and sliders take deterministic AT-SPI routes where
geometry and freshness checks succeed. Remaining visual tasks fall back to the
local VLM. Cloud escalation, when configured, is opt-in per session through the
separate `skynet-cloud-broker` unit.

## Capabilities

- **Observe** — focused-window export via `hyprland_toplevel_export_manager_v1`
  with `zwlr_screencopy_manager_v1` monitor fallback, damage-driven frames,
  explicit fresh-frame requests, Hyprland window/workspace state, and bounded
  AT-SPI snapshots.
- **Decide** — structured adapters first, deterministic AT-SPI controls second,
  pinned local VLM grounding third, optional cloud planner last.
- **Act** — native `zwlr_virtual_pointer_v1` and `zwp_virtual_keyboard_v1`; no
  `/dev/uinput` or privileged helper is required. Unsupported compositors fail
  closed.
- **Guard** — policy enforcement in `skynetd` at execution time (including
  target and freshness validation), confirmation overlays for unknown or
  consequential actions, secret redaction, audit logging, and an independent
  stop socket.

See [DESIGN.md](DESIGN.md) for the full architecture and [SAFETY.md](SAFETY.md)
for the threat model.

## Benchmarks & status

All committed artifacts live under `results/` and regenerate
[RESULTS.md](RESULTS.md). Measurements below were captured on an RTX 3050 6 GB
laptop (Arch Linux, Hyprland `0.57.2`, default `gui-owl-1.5-4b-instruct` at
`context=8192`, `image_max_tokens=704`):

| Scope | Result | Key metrics | Artifact |
|---|---|---|---|
| Synthetic grounding (100 Firefox kiosk pages) | Pass (`thresholds_met: true`) | `full_screen` `200/200` (100%), `crop_only` `98/100` (98%), `0` invalid predictions, `p50` `1,575 ms` / `p95` `1,841 ms` (`n=300`) | [`grounding-gui-owl-1.5-4b-firefox100-t704.json`](results/grounding-gui-owl-1.5-4b-firefox100-t704.json) |
| 30-min VRAM soak | Pass | `60` inferences, `0` errors, peak `4,420 MiB` (`+84 MiB` drift), `p50` `950.3 ms` / max `1,023.2 ms` | [`vram-soak-gui-owl-1.5-4b-30m.json`](results/vram-soak-gui-owl-1.5-4b-30m.json) |
| Batch 15 model-only profile (80 requests, 2 synthetic screens) | Baseline retained | `80/80` hits, `0` failures, startup `1,209 ms`, `p50` `1,086 ms` / `p95` `1,528 ms` / `p99` `2,081 ms`, peak `4,414 MiB` | [`results/batch15/README.md`](results/batch15/README.md) |
| Batch 16 targeted GUI tasks (`T09`, `T10`, `T12`, `T17`) | `20/20` | `5/5` each (`scroll`, `slider`, `form`, `search`), `0` model requests (`atspi` route) | [`results/batch16/README.md`](results/batch16/README.md) |
| Batch 16 multi-step workflows (`T21`–`T23`) | `3/3` | `32` model requests total, `26.5–30.4 s` (within `12`-action / `180 s` caps) | [`results/batch16/README.md`](results/batch16/README.md) |
| Synthetic coordinate projection (`9,000` placements) | `100%` emitted valid | `7,355` emitted inside target rectangles, `1,645` abstained | [`results/batch16/projection.txt`](results/batch16/projection.txt) |

**Current scope & open gates**

- **Platform:** Arch Linux `x86_64` with Hyprland `0.57.2` only. Portal capture,
  other compositors, and privileged input helpers are not implemented
  ([docs/compatibility.md](docs/compatibility.md)).
- **Evaluation coverage:** Batch 20 passed the independent workflow gate (`15/15`,
  `0` flaky, `0` manual rescues; [results/batch20/commands.md](results/batch20/commands.md)).
  In Batch 22B ([results/batch22b/commands.md](results/batch22b/commands.md),
  [RESULTS.md](RESULTS.md)), the release-binary host sweep of the pinned
  default (`GUI-Owl-1.5-4B-Instruct`) improved from `58/90` to **`89/90`
  observed passes (`98.9%`) across `100` planned slots** (`0` manual rescues).
  The legacy 20-task gate remains **BLOCKED** by `10` unavailable KVM VM slots
  (`t03`/`t04`; host QEMU lacks `virtio-vga-gl` / virgl) and `1` flaky task
  (`t14-rename` `4/5`, `1/20 = 5.0%` vs `< 5%`). A 100-screen consented
  personal-app grounding set and induced CUDA OOM recovery remain unmeasured.
- **Thermal caveat:** In Batch 15, the closing `baseline-repeat` drifted `+9.5%`
  at `p95` (`1,528 → 1,674 ms`, starting GPU temp `39.1 → 83.1 °C`), so no
  experimental inference profile was promoted over the baseline default.
- **Cloud broker:** `skynet-cloud-broker` is packaged inactive; cloud
  escalation remains opt-in ([docs/adr/0006-cloud-consent.md](docs/adr/0006-cloud-consent.md)).

## Requirements

- Arch Linux `x86_64` with Hyprland `0.57.2` on Wayland.
- Rust toolchain from [rust-toolchain.toml](rust-toolchain.toml) (`1.100.1`),
  Python `3.14`, `uv`, and `base-devel` to build from source.
- Runtime packages: GTK4, `gtk4-layer-shell`, `libxkbcommon`, `hyprland`,
  `grim`, and `python`.
- NVIDIA GPU with CUDA for local visual mode (tested on RTX 3050 6 GB). The
  pinned `llama.cpp` server and model weights are fetched separately
  ([docs/models.md](docs/models.md)).
- Optional: `wireplumber` for volume controls.

## Install

Full instructions live in [docs/install.md](docs/install.md). From a checkout:

```sh
cd packaging
makepkg
sudo pacman -U ./skynet-0.1.0-1-x86_64.pkg.tar.zst
```

Build and install the pinned `llama-server` to `~/.local/bin/llama-server`
([docs/models.md](docs/models.md)), then fetch and verify the locked model
weights:

```sh
skynet-setup-models --dry-run
skynet-setup-models --yes
```

From a Hyprland session, start the user units and authorize a session:

```sh
systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE
systemctl --user daemon-reload
systemctl --user start skynetd.service skynet-agent-local.service
skynet doctor --services --verify-model
skynetd authorize-start
```

Weights and runtime binaries are never downloaded at startup; fetch scripts
require an explicit `--yes` and SHA-256 verification.

## Usage

```sh
skynet do "open firefox on workspace 2"
skynet status
skynet stop
```

| Command | Purpose |
|---|---|
| `skynet do "<instruction>"` | Run an instruction through the agent service |
| `skynet ask "<question>"` | Ask the local agent a question without running desktop actions |
| `skynet prepare-plan "<objective>"` | Preview up to 12 checkpoint steps for launch, workspace and window-focus capabilities |
| `skynet submit-plan <preview.json>` | Queue a reviewed plan using the existing task runtime |
| `skynet pause-task <id>` / `skynet resume-task <id>` | Pause at a checkpoint or resume a planned task |
| `skynet modify --task-id <id> append_steps <json>` | Append a reviewed checkpoint segment while the task is paused or queued |
| `skynet voice` | Record a short clip in the terminal and print a local transcript |
| `skynet status` | Query agent service state |
| `skynet stop` | Stop the agent and daemon actions, with fallback stop sockets |
| `skynet resume` | Unpause for new work after explicit review (discards suspended task) |
| `skynet resume --task <id>` | Continue an eligible, reviewed visual task after a model outage |
| `skynet resolve-in-doubt --note "<reason>"` | Record audit review of an unknown outcome |
| `skynet doctor [--report] [--services] [--verify-model]` | Check compositor, native input, isolation, user units, and pinned model hashes (`--report` redacts output) |
| `skynet serve` | Run the constrained local agent service directly |
| `skynetd authorize-start` | Authorize a new session from the current Hyprland session |
| `skynet-stop stop \| status` | Independent stop client for the dedicated stop socket |

Open SkyNet Assistant with `skynet-overlay --assistant` or the configured
**Super+Alt+A** shortcut. Enter a desktop instruction such as “Click the Save
button” or “Go to workspace 2”. The panel releases focus before execution.
Use `/do` to explicitly request a desktop task and `/ask` for a conversation.
Structured operations are available while the local vision model is offline.
Start the panel microphone to keep a local listening session active while the
panel is hidden. The compact listening indicator provides mute, reopen and
emergency stop controls. Enter replacement instructions and choose **Revise**
on a planned task to replace its remaining steps. **Pause** holds a queued
plan or pauses after the current step finishes. **Resume** continues the plan.

For accessible multi-page draft forms, name the fields and values explicitly.
For example, enter `Select Region "West", enter Notes "Window seat". Continue
through each page, review the entries and click Save as draft. Do not submit.`
SkyNet verifies each page and the final review before saving, using the
existing confirmation policy.

For voice input, run `./scripts/fetch-voice-model --yes` from the checkout,
then run `skynet voice`. Press Enter to start, Enter again to finish, or Ctrl+C
to discard. Recording stops automatically at 12 seconds. Review the transcript
before using it with `skynet do`. The model initializes on the first
transcription in each invocation.

Continuous listening uses a separate interactive terminal. Install the optional
CPU runtime and fetch the pinned English model from the checkout:

```sh
uv sync --frozen --extra listen
./scripts/fetch-voice-model --model streaming-zipformer-en-2023-06-26 --yes
./scripts/fetch-voice-model --yes
uv run --frozen --extra listen skynet listen
```

In the desktop overlay, select **Start voice chat** to see the live transcript
and streaming reply. Closing the main panel while listening keeps both visible
in the compact overlay. The microphone stays on until you mute it. To hear a
reply, mute the microphone and select **Read aloud** in the main panel. Use
**Use transcript** and **Run task** to review and submit a desktop instruction.

Desktop voice chat auto-sends finals verified by local Whisper. With Whisper
missing or `SKYNET_DESKTOP_VOICE_REFINE=0`, use Zipformer's transcript manually.
Desktop listening uses Whisper's bundled speech detector. Set
`SKYNET_DESKTOP_VOICE_VAD_RMS` in the overlay's environment to use an explicit
PCM RMS threshold instead.

Zipformer supplies live partials and the existing Whisper model refines the
final English transcript. Use `--stream-only` to run just Zipformer.
Use `--device NODE_NAME` to select a PipeWire input, `--endpoint-ms` to tune
trailing silence, or `--wake-phrase "hey skynet"` to require an opening phrase.
Say “task status”, “start task …”, “cancel task”, “cancel running task”, or
“emergency stop”. Review the final text and type the displayed confirmation
for task submission or cancellation. Emergency stop executes immediately.
Type `mute` then Enter
to release the microphone, `unmute` to resume, or Ctrl+C to exit. The listener
processes audio locally and keeps no recordings. [Phase 2.3 report](docs/phase-2.3-report.md)

To use spoken task confirmation, opt in to hands-free listening with a wake
phrase. Add `--duplex` for local spoken feedback when echo cancellation is available.

```sh
uv run --frozen --extra listen skynet listen --hands-free --wake-phrase "hey skynet"
```

Say “Hey SkyNet, click the Save button” and review the detected task. Say
“Hey SkyNet, confirm request” to submit, or “Hey SkyNet, decline request” to
discard it. Use “Hey SkyNet, modify the current task to …” to revise an active
task, or “Hey SkyNet, emergency stop” to stop the runtime. The daemon still
requires its own approval for consequential actions.

Defaults live in [config/example.yaml](config/example.yaml): focused-window
capture up to 12 fps, `memfd` transport, `local` privacy mode, `balanced`
policy with confirmation for unknown raw input.

## Safety model

- The agent proposes actions; `skynetd` validates and policy-checks every
  action immediately before execution, including target and freshness checks.
- Unknown raw input and consequential actions require approval on a separate
  overlay surface with independent input provenance; timed-out requests fail
  closed.
- Local mode disables network egress for the agent service. `llama-server` runs
  in a private network namespace behind a Unix socket.
- Frame buffers are sealed read-only before publication and stay in memory
  during normal operation. Debug recording is opt-in.
- Input state is released on exit, failure, and disconnect. Same-UID and
  `SIGKILL` boundaries are documented in [docs/security.md](docs/security.md)
  and [SAFETY.md](SAFETY.md).

## Testing and development

Run the locked fast suite (`uv lock --check`, `rustfmt`, build, Clippy with
`-D warnings`, Rust tests, Ruff, strict `mypy`, and `pytest`):

```sh
./scripts/check
```

GUI, input, and isolation suites run inside a disposable nested Hyprland
session:

```sh
./scripts/test-session -- ./scripts/test-native
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
```

Regenerate [RESULTS.md](RESULTS.md) from committed artifacts:

```sh
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
```

See [docs/testing.md](docs/testing.md) for isolation details, lifecycle tests,
and benchmark reproduction commands.

## Repository layout

| Path | Contents |
|---|---|
| `agent/` | Python agent service, CLI, adapters, evaluation harness, tests |
| `crates/skynetd/` | Rust daemon: capture, input, context, AT-SPI, policy gate, IPC |
| `crates/overlay/` | GTK4 layer-shell overlay |
| `crates/protocol/` | Shared wire protocol types |
| `crates/fixture-gui/` | GTK4 fixture app for isolated tests |
| `proto/` | Wire protocol schemas and fixtures |
| `config/` | Pinned model/voice locks, example config, systemd user units |
| `scripts/` | Checks, benchmarks, model fetch/verify, nested test session, eval |
| `tasks/` | 20-task evaluation suite, 3 long-horizon workflows, intent manifests |
| `tests/` | Contract, security, compatibility, and isolation tests |
| `docs/` | Install, model, testing, security, compatibility, troubleshooting, ADRs |
| `packaging/` | Arch `PKGBUILD`, launcher, and user service packaging |
| `results/` | Committed measurement artifacts (incl. Batch 15, Batch 16, Batch 20, and Batch 22B) |
| `spike/` | Phase 0 capture, input, and overlay prototype |

## Documentation

| Document | Scope |
|---|---|
| [RESULTS.md](RESULTS.md) | Generated report from committed measurement artifacts |
| [DESIGN.md](DESIGN.md) | Architecture, processes, IPC, observation model, action schema, control loop |
| [PROBLEMS.md](PROBLEMS.md) | Wayland/Arch failure modes and mitigations |
| [MODEL.md](MODEL.md) | Model baseline, comparisons, VRAM budget, serving, evaluation |
| [SAFETY.md](SAFETY.md) | Threat model, policy engine, confirmations, prompt injection, kill switch |
| [ROADMAP.md](ROADMAP.md) | Phases, deliverables, exit criteria, risks |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | Build plan, interfaces, tests, isolation, packaging |
| [EVALUATION.md](EVALUATION.md) | Metrics, 20-task suite, comparison methodology |
| [ADR-0001.md](ADR-0001.md) | Architecture decision record and rejected alternatives |
| [docs/adr/](docs/adr/) | Capture, input, overlay, model, and cloud-consent ADRs (`0002`–`0006`) |
| [docs/install.md](docs/install.md) | Arch Linux installation and user services |
| [docs/models.md](docs/models.md) | Model supply chain, pinned artifacts, `llama.cpp` isolation |
| [docs/testing.md](docs/testing.md) | Test commands and disposable session isolation |
| [docs/phase-2.9-report.md](docs/phase-2.9-report.md) | Opt-in proactive monitoring, permissions, and evaluation |
| [docs/security.md](docs/security.md) | Trust boundaries, hardening, verification evidence |
| [docs/compatibility.md](docs/compatibility.md) | Supported compositor profiles and status |
| [docs/threat-test-matrix.md](docs/threat-test-matrix.md) | Red-team test matrix and VM runbook |
| [docs/release-v0.1.md](docs/release-v0.1.md) | Batch 22B production-readiness audit, release checklist, and GO/NO-GO verdict |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common startup and service failures |

## Non-goals (v1)

- Cross-platform support — Hyprland first; other compositors later.
- Unattended autonomous runs — designed as a supervised, interruptible co-pilot.
- Cloud-only operation — cloud escalation is opt-in per session.
- Replacing your shell, editor, or automation tools — SkyNet drives them.

## License

MIT. See [LICENSE](LICENSE).
