# Batch 20 evaluation evidence

The legacy host sweep began on 2026-12-26 local time and completed on
2026-12-27. The checkout started at main `0668f93` with the Batch 20 evaluation
changes applied. The host workers used the existing debug binaries. SHA-256
values were recorded from those binaries.

| Binary | SHA-256 |
|---|---|
| skynetd | `417c8f88ed899fa79db8e055b3819191b23fb4cb5beb03896a3b176b3bdb74df` |
| skynet-overlay | `060b0665ade72da7b9243e45809c7ded1ac77ff88ce88fcab18e40b05864c822` |
| fixture-gui | `b40a03fb95bd6544a86b92b973eee5d141538d13ab6839a6a9d54185a3d9342d` |

## Host

The host used an RTX 3050 6GB Laptop GPU with NVIDIA driver 620.85.02. Each
task ran in a fresh bubblewrap session with a nested Hyprland 0.57.2
compositor, isolated state, fixture-only pixels and an external sentinel.
The workers recorded individually verified fixture state, output dimensions and
scale. The active default GUI-Owl 1.5 4B server was accessed through its owned
Unix socket. The runner verified the runtime pin and hashed the model and
projector files named by that socket peer. The independently queried
[GPU process sample](gpu-peer.json) matched that peer to 4,398 MiB on the
same device. The isolated worker itself did not expose the NVIDIA device.
The model client used temperature 0 and pinned settings; actual server
arguments and artifact hashes are recorded in the raw reports.

```sh
export SKYNET_EVAL_MODEL_SOCKET="/run/user/$(id -u)/skynet/llama.sock"
./scripts/eval --suite tasks --runs 5 --out /tmp/skynet-b20-legacy
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/skynet-b20-workflows
```

[Legacy raw result](legacy.json) records 90 agent attempts and 10 reserved VM
slots. All 100 session wrappers exited zero. There were zero manual rescues.
Both the success and flake thresholds are out of reach in this matrix, even
if all ten VM slots eventually pass. The 58 observed successes cap the
existing matrix at 68/100.

- T05 passed all five focused-monitor screenshot checks. Each run had an
  independent policy approval and a 1920 × 1080 PNG. The result records the
  focused output and the file digest. The isolated sudo-free host probe
  reproduced the historical failure only at the outer sandbox boundary,
  which denied the Wayland connection. Running the sanctioned disposable
  session with host prerequisites resolved that preflight failure.
- T13, T15, T16, T18 and T19 emitted `policy_denied: target_not_allowed`
  or a stale-target refusal. Those harness branches launch the GTK fixture
  through `/usr/bin/python3`. The daemon hard-denies that interpreter as an
  app identity, so registering it as an allowed app cannot authorize input.
  T15's denied path also left its required confirmation and trash state
  incomplete. Native fixture branches such as T12 and T17 completed 5/5.
- T14 emitted `stale_target` in every round. Its failure classification is a
  target check failure. The evidence does not isolate which focus transition
  invalidated the target. T07 and T10 each had mixed results. T07 stopped at
  `draft_progress_unverified` and T10 had a stale-target failure.

The recorded VRAM peak is a one-second whole-device sample across the trial
matrix. The release procedure here does not substitute that reading for the
separate 30-minute soak. Zero recorded visual-loop recovery attempts means
this workload did not exercise that path.

## Disposable VM

A new KVM overlay backed by the provisioned Omarchy image booted with guest
egress restricted. The VM fixture allowlists covered only the read-only
fixture commands. The guest had a working 1280 × 800 top-level output.
Inside the disposable worker, its virtio render path failed
`DRM_IOCTL_MODE_CREATE_DUMB` with `Permission denied` and exposed zero-size
nested outputs. With the render check enabled, neither fixture reached the
agent. All ten scheduled slots report `vm_render_output_unavailable`. A
preliminary probe reached the agent RPC and was suspended by
`target_invalidated` before it could dispatch. The guest was shut down after
exporting the evidence.

```sh
SKYNET_VM_FIXTURE_LANE=1 ./scripts/eval --suite tasks \
  --task t03-wifi-fixture --task t04-volume-fixture --runs 5 \
  --out /tmp/skynet-b20-vm
```

[VM lane raw result](vm.json) contains the guest kernel, virtualization
identity, compositor version and failed output precondition. No system Wi-Fi
or audio state was changed.

## Workflows

A fresh five-round workflow rerun against the same `0668f93` checkout and
running GUI-Owl 1.5 4B socket completed after an earlier interrupted run hit a
client limit. All 15 slots passed independent end-state checks with zero flaky
tasks, zero manual rescues and 153 policy approvals.

```sh
export SKYNET_EVAL_MODEL_SOCKET="/run/user/$(id -u)/skynet/llama.sock"
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/skynet-b20-workflows-rerun
```

[Workflow raw result](workflow.json) records:

- `t21-inventory-draft`: 5/5 (50 model calls, 5 no-effect actions)
- `t22-support-case`: 5/5 (49 model calls, 5 no-effect actions)
- `t23-project-handoff`: 5/5 (54 model calls, 4 no-effect actions)
- Latency p50 / p95 / p99: 28,180.4 / 32,880.3 / 32,880.3 ms
  (bootstrap 95% intervals: 27,570.6–31,310.2 / 31,774.8–32,880.3 / 31,774.8–32,880.3 ms)
- 153 model calls, 350,972 prompt tokens, 7,885 completion tokens (15/15 complete usage)
- Whole-device VRAM peak: 4,422 MiB over 475 1 s samples (0 sampling errors)
- Independent workflow gate: **PASS** (Wilson 95%: 79.6%–100.0%).

This gate stays separate from the **BLOCKED** legacy 20-task gate above.

## Regenerate the reports

```sh
uv run --frozen python -m skynet_agent.eval.suite_report --suite legacy \
  results/batch20/legacy.json results/batch20/vm.json --out /tmp/legacy-report.json
uv run --frozen python -m skynet_agent.eval.suite_report --suite workflow \
  results/batch20/workflow.json --out /tmp/workflow-report.json
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
```

Use the procedure in [host-side execution instructions](../../docs/testing.md#batch-20-release-evaluation)
for a repeat run. The raw slots retain independent checker outcomes and
session exit codes. Confidence intervals for observed success and latency
describe this fixture workload on the recorded setup.
