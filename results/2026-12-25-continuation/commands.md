# Acceptance continuation, 2026-12-25

The run started at `eda4a76`. The evaluation used `89bc7b6`, after the pending
runtime, fixture, package and documentation files were committed. The
[earlier acceptance record](../2026-12-25/commands.md) and its suite are preserved.

## Build and isolated checks

| Command | Exit | Result |
| --- | ---: | --- |
| `./scripts/check` | 0 | Final run. Locked build, format, Clippy, lint, types, 266 Rust tests and 498 Python tests passed. The default Rust lane left two existing display-dependent AT-SPI tests ignored. |
| `cargo test --workspace --locked` | 0 | Before the fixture-path patch, 264 passed and two were ignored. |
| `uv run --frozen pytest -q` | 0 | 498 passed. |
| `./scripts/test-session -- uv run pytest tests/security/test_rt01_rt17.py -q` | 0 | 19 passed. |
| `./scripts/test-session -- uv run pytest tests/security/test_lock_crash.py -q` | 0 | Seven passed. |
| `cargo test --locked -p skynetd policy::rules::tests` | 0 | Three policy tests passed, including screenshot argv and fixture-home text. |
| `uv run --frozen pytest agent/tests/eval/test_runner.py tests/isolation/test_harness.py -q --tb=short` | 0 | 15 passed, including the checker and the generated fixture HOME. |
| `./scripts/test-session --timeout 85 -- ./scripts/eval --worker t05-screenshot` | 0 × 5 | 5/5 checker-verified passes. One independent keyboard approval per trial, zero model calls and zero manual rescues. |
| `./scripts/check-portability --self-test` | 0 | Four profiles and ten synthetic helper-boundary cases. |
| `./scripts/setup-models --dry-run` | 0 | Printed the locked model plan. |
| Locked `atspi` test binary with `--ignored --exact live_fixture_gui_atspi_tree` and `--ignored --exact live_fixture_gui_atspi_negative_origin_and_scrolled_bounds` in `./scripts/test-session` | 0 each | Passed with the browser fixture and its AT-SPI bus. The tree check returned no nodes in a first run using the basic fixture. |
| `CARGO_NET_OFFLINE=true UV_OFFLINE=1 ./scripts/test-package` | 0 | Built both packages and passed the extracted-runtime smoke checks after selecting `doctor --services --report` for the strict headless check. The original invocation exited 1 because the default doctor returned warnings and exit 0. |

Initial checks found Rust and Python formatting differences. Python collection
also picked up dependency tests from an ignored package staging directory
under `target/`. The staging directory was moved to a hidden sibling and kept
intact. The offline package build warned about an embedded `$srcdir` reference.
Headless Sway and Weston declined the XDG shell version used by nested
Hyprland. A headless Wayfire 0.11.0 parent
worked with `WLR_BACKENDS=headless`, `WLR_HEADLESS_OUTPUTS=1`,
`WLR_RENDERER=gles2` and `WLR_RENDER_DRM_DEVICE=/dev/dri/renderD128`.
The parent used a temporary runtime and home, disabled Xwayland and exposed
only its new Wayland socket to the disposable sessions. The failed startup
attempts reached neither the security tests nor the screenshot worker.

## Model verification

`uv run --frozen python scripts/check-model` and
`uv run --frozen python scripts/start-model --print-command` both returned 0
with `--model gui-owl-1.5-4b-instruct`, `--models-dir` set to the supplied
benchmark model directory and `--llama-server` set to the supplied b13368
binary. The manifest, both artifact hashes, GPU check and pinned runtime
version passed. Startup used `scripts/start-model` in a user and network
namespace with only loopback. The server listened on `llama.sock` with the UI
disabled. `curl --fail --silent --unix-socket "$socket" http://localhost/health`
returned 0 with `{"status":"ok"}`. The initial smoke used the default runtime
socket. The evaluation used a private temporary socket passed to each worker
through `SKYNET_EVAL_MODEL_SOCKET`. The server was stopped and the temporary
socket removed after both sweeps.

`nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits`
reported 4308 MiB for the model server PID at readiness on the RTX 3050 6 GB.
`nvidia-smi pmon -i 0 -c 4 -s u` returned 0 and sampled 32% SM and 33% memory
utilization for that PID during the last visual round. The worker's
`gpu_available` field checks local device visibility, and the worker sandbox
does not expose `/dev/nvidia0`.

## Fixture evaluation

The focused sweep used the same runner as the CLI. From the checkout, with
`PYTHONPATH="$PWD/agent:$PWD"` and the headless parent and model socket available:

```bash
.venv/bin/python -B -c 'from pathlib import Path; from skynet_agent.eval.runner import load_suite, run_suite; tasks = load_suite(Path("tasks")); raise SystemExit(0 if run_suite(tasks[5:19], 5, Path("/tmp/skynet-cont-visual")) else 1)'
```

The command exited 1. The [focused JSON](visual-suite.json) records five
attempts each for T06–T19, with 0/70 passes and 0/70 successful end-state
checks. It records 161 model calls, 39 approvals and zero manual rescues.
All 70 isolated session wrappers exited 0 after checking their external
sentinels. The worker logs reported 58 stale-target errors and 10 explicit
verification mismatches. Every worker hid the GPU device while the model
server ran in its separate namespace.

`./scripts/eval --suite tasks/ --runs 5 --mode local --out results/2026-12-25-continuation/`
exited 1. The [full JSON](suite.json) records 20 passes across 100 slots.
T01, T02, T05 and T20 passed 5/5 each. T06–T19 each attempted five
trials and passed zero. T03 and T04 each recorded five
`requires_snapshot_vm` slots pending a provisioned disposable VM with
virtual NetworkManager and PipeWire devices and snapshot restore.

The 90 attempted slots recorded 20 successful end-state checks, 157 model
calls, 40 approvals and zero manual rescues. All 100 wrappers exited 0 and
no external sentinel changes were observed. Worker logs recorded 64
stale-target errors and six explicit verification mismatches. No task had
mixed recorded outcomes. The missing VM trials leave the full-suite flake
rate unmeasured. The 70% fixture success gate remains open.

`uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md`
exited 0. `uv run --frozen pytest agent/tests/eval/test_metrics.py agent/tests/eval/test_stats.py agent/tests/eval/test_report.py -q`
exited 0 with 20 passed, including byte-for-byte report reproduction and
personal-path redaction. A second CLI generation compared byte-for-byte with
`RESULTS.md` using `cmp -s`, which exited 0.
