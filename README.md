# SkyNet

A local-first desktop agent for Arch Linux and Hyprland. SkyNet takes a typed
instruction (with optional push-to-talk voice input), routes it through
structured adapters before consulting a local vision-language model, and
executes actions through a native Wayland daemon that validates every action
immediately before input.

SkyNet is a 0.1.0 prototype. The release gate is currently blocked; see
[Project status](#project-status).

## Architecture

Three user-session processes share `$XDG_RUNTIME_DIR/skynet/daemon.sock` over
versioned JSONL IPC. Frames stay in memory and cross the socket as sealed
`memfd` descriptors, never as inline base64 or per-frame PNG files.

```
skynet CLI ──▶ skynet-agent (Python) ──▶ skynetd (Rust) ──▶ Hyprland
                    │                        │
                    ├─ llama-server (UDS)    └─ skynet-overlay (GTK4)
                    └─ cloud broker (opt-in)
```

| Process | Language | Responsibility |
|---|---|---|
| `skynet-agent` | Python | Session state machine, structured router, local VLM client, proposal validation, post-action verification, audit log |
| `skynetd` | Rust | Capture, context, native virtual input, sealed frame transport, final policy gate, input release on failure |
| `skynet-overlay` | Rust / GTK4 | Click-through pointer and annotation surface; approval is a separate non-click-through surface |
| `llama-server` | C++ | Local VLM behind the pinned runtime, isolated in its own network namespace and shared Unix socket |

Known actions (launch app, focus window, switch workspace, media control, and
similar) use structured adapters with no model call. Visual tasks fall back to
the pinned local model. Cloud escalation, if configured, is opt-in per session
through a separate broker service.

## What it covers

- **Observe** – focused-window export via `hyprland_toplevel_export_manager_v1`
  with `zwlr_screencopy_manager_v1` monitor fallback, damage-driven frames,
  explicit fresh-frame requests, Hyprland context, and optional AT-SPI.
- **Decide** – structured router first; local VLM grounding second; optional
  cloud planner last.
- **Act** – `zwlr_virtual_pointer_v1` and `zwp_virtual_keyboard_v1`; no
  `/dev/uinput` or privileged helper is required. Unsupported compositors fail
  closed.
- **Guard** – policy check in `skynetd` at execution time, confirmation for
  unknown or consequential actions, secret redaction, audit log, and an
  independent stop path.

See [DESIGN.md](DESIGN.md) for the full design and [SAFETY.md](SAFETY.md) for
the threat model.

## Project status

SkyNet is under active development and is not ready for general use.

- The [local fixture evaluation](RESULTS.md#local-fixture-evaluation) is
  **BLOCKED**: the suite ran in a host where the GPU and model were
  unavailable, so coverage is incomplete. All task results, blockers, and
  failed checks are listed in [RESULTS.md](RESULTS.md).
- Phase 2 Task 11 is recorded as a **miss**: the T06–T10 5-run gate failed
  (`T07` 0/5), and the 200-action click loop measured p50 981.8 ms against a
  250 ms target. Grounding thresholds passed on 100 locally generated Firefox
  pages (not 100 consented personal-app screens) at `image_max_tokens=704`,
  with p50 1356 ms and zero invalid proposals. The 30-minute VRAM soak peaked
  at 4707 MiB, below the 5.5 GB target. Details and caveats are in
  [RESULTS.md](RESULTS.md).
- Only Hyprland 0.57.2 on Arch Linux is supported. Portal capture, other
  compositors, and a privileged input helper are not implemented; see
  [docs/compatibility.md](docs/compatibility.md).
- Cloud escalation is a policy and design decision only; the separate
  `skynet-cloud-broker` unit is installed inactive. See
  [docs/adr/0006-cloud-consent.md](docs/adr/0006-cloud-consent.md).

Measured artifacts are committed under `results/` and regenerated into
[RESULTS.md](RESULTS.md) from those files. Scopes that were not measured are
marked as such there; no claim in this repository should be read as broader
than its recorded artifact.

## Requirements

- Arch Linux x86_64 with Hyprland 0.57.2 on Wayland.
- Rust toolchain from [rust-toolchain.toml](rust-toolchain.toml) (1.100.1),
  Python 3.14, `uv`, and `base-devel` to build from source.
- GTK4, `gtk4-layer-shell`, `libxkbcommon`, `hyprland`, `grim`, and
  `python` for the installed package.
- NVIDIA GPU with CUDA for local visual mode (tested on an RTX 3050 6 GB).
  The pinned `llama.cpp` build and model weights are separate downloads; see
  [docs/models.md](docs/models.md).

`wireplumber` is an optional dependency for volume controls.

## Install

The authoritative steps are in [docs/install.md](docs/install.md). From a
checkout:

```sh
cd packaging
makepkg
sudo pacman -U ./skynet-0.1.0-1-x86_64.pkg.tar.zst
```

Build and install the pinned `llama.cpp` server to `~/.local/bin/llama-server`
as described in [docs/models.md](docs/models.md), then fetch and verify the
pinned model artifacts:

```sh
skynet-setup-models --dry-run
skynet-setup-models --yes
```

From a Hyprland session, start the user units and authorize the session:

```sh
systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE
systemctl --user daemon-reload
systemctl --user start skynetd.service skynet-agent-local.service
skynet doctor --report
skynetd authorize-start
```

Model weights and the pinned runtime are never downloaded at application
startup. Download scripts require an explicit `--yes` after verification.

## Usage

```sh
skynet do "open firefox on workspace 2"
skynet status
skynet stop
```

| Command | Purpose |
|---|---|
| `skynet do "<instruction>"` | Run an instruction through the agent service |
| `skynet status` | Query agent service state |
| `skynet stop` | Stop the agent and daemon actions, with fallback stop sockets |
| `skynet resume` | Unpause for new work after explicit review (discards suspended task) |
| `skynet resume --task <id>` | Continue an eligible, reviewed visual task after a model outage |
| `skynet resolve-in-doubt --note "<reason>"` | Record audit review of an unknown outcome |
| `skynet doctor [--report] [--services]` | Check compositor, native input, isolation, and models; `--report` prints redacted diagnostics |
| `skynet serve` | Run the constrained local agent service directly |
| `skynetd authorize-start` | Authorize a new session from the current Hyprland session |
| `skynet-stop stop \| status` | Independent stop client for the dedicated stop socket |

Defaults live in [config/example.yaml](config/example.yaml): focused-window
capture at up to 12 fps, `memfd` transport, local privacy mode, balanced policy
with confirmation for unknown raw input.

## Safety model

- The agent proposes actions; `skynetd` validates and policy-checks every
  action immediately before execution, including target and session freshness.
- Unknown raw input and consequential actions require confirmation on a
  separate surface with independent input provenance; a timed-out request is
  denied.
- Local mode has no network egress from the agent service. The model server
  runs in a private network namespace and communicates over a Unix socket.
- Frame bytes are sealed and read-only before publication; ordinary operation
  keeps frames in memory only. Debug recording is opt-in.
- Input is released on normal exit, failures, and disconnects; the limits of
  `SIGKILL` cleanup and same-UID security boundaries are documented rather
  than assumed. See [docs/security.md](docs/security.md) and
  [SAFETY.md](SAFETY.md).

## Testing and development

Fast locked checks run with:

```sh
./scripts/check
```

This covers `uv lock --check`, Rust formatting, build, Clippy with warnings as
errors, Rust tests, Ruff, mypy in strict mode, and pytest. GUI, input, and
security suites run in a disposable nested Hyprland session:

```sh
./scripts/test-session -- ./scripts/test-native
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
```

See [docs/testing.md](docs/testing.md) for the isolation model, protocol
probes, lifecycle checks, confirmation tests, and benchmark commands.
Regenerate the committed results report with:

```sh
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
```

## Repository layout

| Path | Contents |
|---|---|
| `agent/` | Python agent service, CLI, adapters, eval harness, tests |
| `crates/skynetd/` | Rust daemon: capture, input, context, policy gate, IPC |
| `crates/overlay/` | GTK4 layer-shell overlay |
| `crates/protocol/` | Shared protocol types |
| `crates/fixture-gui/` | GTK4 fixture application for isolated tests |
| `proto/` | Wire protocol schemas and fixtures |
| `config/` | Pinned model and voice locks, example config, user units |
| `scripts/` | Checks, benchmarks, model fetch/verify, test session, evaluation |
| `tasks/` | 20-task evaluation suite, three long-horizon workflows, and intent manifests |
| `tests/` | Contract, security, compatibility, and isolation tests |
| `docs/` | Install, model, testing, security, compatibility, troubleshooting docs and ADRs |
| `packaging/` | Arch PKGBUILD, launcher, and user service packaging |
| `results/` | Committed measurement artifacts |
| `spike/` | Phase 0 capture, input, and overlay prototype |

## Documentation

| Document | Scope |
|---|---|
| [RESULTS.md](RESULTS.md) | Generated report from committed measurement artifacts |
| [DESIGN.md](DESIGN.md) | Architecture, processes, IPC, observation model, action schema, control loop, configuration |
| [PROBLEMS.md](PROBLEMS.md) | Wayland/Arch failure modes and how each is handled |
| [MODEL.md](MODEL.md) | Model baseline, fallback comparison, VRAM budget, serving, evaluation |
| [SAFETY.md](SAFETY.md) | Threat model, policy engine, confirmations, prompt injection, privacy, kill switch |
| [ROADMAP.md](ROADMAP.md) | Phases, deliverables, exit criteria, risks |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | Build plan, exact files and interfaces, tests, isolation, packaging |
| [EVALUATION.md](EVALUATION.md) | Metrics, 20-task suite, comparison methodology |
| [ADR-0001.md](ADR-0001.md) | Architecture decision record and rejected alternatives |
| [docs/adr/](docs/adr/) | Capture, input, overlay, model, and cloud-consent decisions |
| [docs/install.md](docs/install.md) | Arch Linux installation and user services |
| [docs/models.md](docs/models.md) | Model supply chain, pinned artifacts, llama.cpp isolation |
| [docs/testing.md](docs/testing.md) | Test commands and disposable session isolation |
| [docs/security.md](docs/security.md) | Trust boundaries, hardening, verification evidence |
| [docs/compatibility.md](docs/compatibility.md) | Supported compositor profiles and status |
| [docs/threat-test-matrix.md](docs/threat-test-matrix.md) | Red-team test matrix and VM runbook |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Common startup and service failures |
| [SKYDIVE-RESEARCH.md](SKYDIVE-RESEARCH.md) | Research notes on Skydive and what this project adopts or rejects |

Deeper research notes are kept in `.serena/memories/skydive/`.

## Non-goals (v1)

- Cross-platform support. Hyprland first; other compositors later.
- Fully autonomous long-running work. This is a co-pilot you watch and can
  interrupt.
- Cloud-only operation. Cloud is opt-in per session.
- Replacing your shell, editor, or automation tools. It drives them.

## License

MIT. See [LICENSE](LICENSE).
