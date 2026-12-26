# SkyNet Security Architecture & Known Gaps

This document summarizes the **implemented** security controls, systemd sandboxing, lock/crash fail-safe behavior, and **explicitly open gaps** as of 2026-12-24. See [SAFETY.md](../SAFETY.md) for the normative threat model and [threat-test-matrix.md](threat-test-matrix.md) for RT-01..RT-17 coverage.

## 1. Trust Boundaries

1. **Untrusted model output:** Both `llama-server` responses and AT-SPI trees are untrusted data. Models emit JSON/tool-call proposals constrained by compact GBNF (`agent/skynet_agent/models/gbnf.py`) and cannot invoke shell commands, arbitrary paths, or raw device ioctls.
2. **Daemon final gate (`skynetd`):** Enforces `SO_PEERCRED` same-UID peer checks, `0700` runtime/state dirs, `0600` Unix sockets, schema limits, deny-first policy, budgets, target freshness (`observation_seq`), and single-use confirmation capabilities.
3. **Confirmation surface:** Spawned with a preconnected fd (`--confirm-fd 3`) with no agent-accessible socket path. Live frame capture pauses during confirmation launch (`confirmation_starting`) and while pending (`injection_suspended()`) so stationary windows keep their approved `observation_seq`; any changed target identity invalidates the approval (`target_or_observation_changed`).

## 2. Session Continuity & Crash Matrix (`SessionGuard`)

The native daemon pins the local logind user, Wayland session ID and nonzero VT.
It watches logind signals and checks the current active, unlocked, awake login
over the system bus before capture and dispatch. A missing login, greeter,
remote login or unreadable property fails closed. Hyprland has a separate
event stream during confirmation. One lock source cannot clear another.
Unlock, wake, socket recovery and returning to the original VT do not resume work.

| Disruption | Expected boundary | Source-level evidence |
| --- | --- | --- |
| Lock, suspend, VT or login loss | Pause, cancel approvals and freeze observation. Require explicit review. | `session_guard`, `lifecycle` with injected events |
| Focus or target change during approval | Recheck the lease, observation, active window and target after journal I/O. Reject the old action. | `confirmation`, `lifecycle` with synthetic keyboard and pointer targets |
| Monitor removal, compositor socket EOF | Pause on loss. Retry only the pinned event socket. A new instance needs new Wayland objects. | `lifecycle` with a temporary socket |
| Agent disconnect or watchdog expiry | Cancel owned input, discard stale frames, block capture without a live lease. | `lifecycle` |
| Daemon death | Recover budget and mark unfinished dispatch in doubt. Require authorized rebind. | `lifecycle` journal restart tests |
| Model death | Pause visual work with `model_unavailable`. Recheck cached visual plans and check the model socket identity and peer PID again on confirmation release. Only independently validated structured work can proceed without inference. | `test_lock_crash.py` and a local listener closed during approval |

A session generation follows dispatched work and captured frames across worker
queues. Pause and rebind invalidate the old generation. The input and adapter
cancellation path rechecks the live desktop and lease outside the state lock.
Checks before delivery cannot establish how an actual compositor orders input
and lock events. The VM checks below are required for that claim.

## 3. AT-SPI & Secret Redaction Rules

- Raw AT-SPI editable field **text values are never queried or sent** to models. Only `filled: Option<bool>` (from `org.a11y.atspi.Text.CharacterCount > 0`) is read for non-sensitive text roles (`entry`, `text`, `text box`, `document text`).
- Sensitive/password roles strip `name`, `actions`, and force `filled = None`; any sensitive role triggers immediate user handoff before calling the model.
- `for_cloud()` returns `[]` by default and omits `filled` and editable names even when opted in. `for_audit()` strips editable names and `filled`.
- `sk-` / token prefixes, private key blocks, and home-wide deletes (`/home/<user>`, `/home/<user>/*`, `rm -rf` on dangerous paths) are unconditionally denied in both Rust (`crates/protocol/src/policy.rs`) and Python (`agent/skynet_agent/policy.py`).

## 4. Systemd Service Hardening

The native daemon requires the graphical user manager's `XDG_SESSION_ID`,
`WAYLAND_DISPLAY` and `HYPRLAND_INSTANCE_SIGNATURE`. Its unit drops capabilities,
uses `NoNewPrivileges`, private devices and temporary files, a read-only home,
strict system protection, kernel and cgroup protections and a system-call
allowlist. It needs no raw input device. Its shared private runtime directory
holds socket paths. Persistent writes are limited to the recovery journal
and explicitly requested screenshots under `Pictures/SkyNet`.

All three local units request separate `PrivateNetwork=yes` namespaces.
The daemon and model use `AF_UNIX`. The local agent also allows IPv4 and IPv6
for loopback. An address-family filter cannot isolate network routes or police
what a reachable Unix peer does. Treat `IPAddressDeny=any` as additional
protection only where the manager can enforce it. Test actual namespaces,
filesystem Wayland and bus sockets, sealed frame transfer and child processes
under the deployed restrictions. A transient copy of unit settings is insufficient.

## Batch 18 hardening

The daemon authenticates Unix peers by effective UID and binds actions to the
active connection lease. An unauthorized proposal can record a redacted error
but cannot record a proposal against the current session. Wire readers reject
duplicate JSON object members, including escaped aliases. The daemon holds
descriptors to their line, limits concurrent connections to 32, and closes a
connection when it exceeds 8,192 distinct request IDs. Each request has a
30-second read deadline, and response writes have a 30-second socket timeout.

Visual tasks pause for recognized instruction overrides and forged provenance
markers in observation text, titles or accessibility names. Text in model
prompts retains its provenance. Cloud history filters credential-shaped keys
as well as values. The cloud path still requires explicit review of the exact
crop and grant. Text filters have incomplete coverage of paraphrases and images.
The review grants access to the selected pixels, including anything sensitive
that the selected area contains.

Confirmation expiry uses elapsed time and the wall-clock deadline. Clock
rollback cannot extend an approval. Expired nonce records are pruned as new
approvals are recorded. Loss of an established emergency-stop subscription
pauses input. The daemon checks the stop peer's UID, bounds control frames,
and shuts down the subscriber with the service.

The 2026-12-26 OSV scan covered both lockfiles. It reported [one Pillow
advisory](https://osv.dev/vulnerability/GHSA-rr9w-vmjp-9cg9) for the unused
`ImageMath` path and three unmaintained Rust packages ([zbus_names](https://osv.dev/vulnerability/RUSTSEC-2026-0371),
[zvariant](https://osv.dev/vulnerability/RUSTSEC-2026-0370), and
[zvariant_derive](https://osv.dev/vulnerability/RUSTSEC-2026-0372)). The scan
reported no fixed versions. The model verifier passed its synthetic manifest,
checksum and invalid-artifact checks. Deployed weights and a real generation
were outside this run.

See the [Batch 18 test results](threat-test-matrix.md#batch-18-verification)
for the fixture results and deployment gaps.

## Task 16 verification

### 2026-12-25 isolated verification

This run used a dirty checkout based on `5968bec`, disposable test-session
namespaces and nested Hyprland 0.57.2. It did not use a clean guest or
a physical test seat. Older guest and packaged-unit results below are historical.

| Command inside `./scripts/test-session` | Exit | Observation |
| --- | ---: | --- |
| `-- uv run pytest tests/security/test_rt01_rt17.py -q` | 0 | 19 passed, including both regressions. No skipped cases. |
| `--timeout 600 -- ./scripts/test-security` | 1 × 6, then 0 twice | Both passes included 89 Python tests and all five Rust test binaries. Held drag and held Ctrl each passed 50/50 twice. Slowest checks were 0.466 s and 0.077 s on the first pass, 0.457 s and 0.094 s on the second. The fake provider received one approved crop per pass. |
| `-- uv run pytest tests/security/test_lock_crash.py -q` | 0 | Seven passed with simulated events. |
| `--timeout 120 -- ./scripts/test-session-reconnect` | 0 | Fresh compositor, explicit rebind and new sealed frame. |
| `--timeout 120 -- ./scripts/test-session-stale-target` | 0 | Focus change, virtual output removal and window closure cancelled approval. Both counts stayed at one. |
| `--timeout 120 -- ./scripts/test-session-stale-target --gtk` | 0 | Same outcomes with the GTK surface. |
| `--timeout 120 -- ./scripts/test-session-stale-target --disconnect` | 0 | Held drag cancelled. Independent click and typing passed. |
| `--timeout 600 -- ./scripts/test-agent-service` | 1, 0, 0 | Initial Firefox launch rejected as stale. Final launch 1485.99 ms with zero model calls. Emulated namespace check only. |
| `-- systemd-analyze verify config/skynetd.service` | 1 | Missing /usr/bin/skynetd. |
| `-- skynet doctor --services --report` | 1 | Missing installed skynet. The source module's separate `doctor --report` returned 0 with ok and redacted true. |

Four earlier aggregate security runs timed out on lowercase typing after
the first held drag. Two more stopped on a diagnostic check that compared
whole GTK allocations with the cropped window. A separate held-drag run
passed 50/50. The final harness checks the actual input points and requires
a different observed field value before every kill, so previous successful
typing cannot satisfy recovery. The original timing failure has no confirmed
root cause. No external sentinel change was reported. Reproducing these
tests requires the matching working-tree daemon, agent and lifecycle
harness. The evidence commit alone does not include those service changes.

**Task 15 privacy is BLOCKED.** The dummy worker set both core limits to
zero, verified dumpable 0, locked and released 8 MiB and refused the same
reservation at a 4096-byte soft limit. Budget 8 MiB per worker including
copies. Decline sensitive capture before copying data and hand off manually
on reservation failure, unknown swap encryption or missing dump protection.
Active swap could not be classified as encrypted. No deployed worker
attestation or crash artifact check ran. The [privacy procedure](threat-test-matrix.md#sensitive-mode-verification)
requires a disposable guest with running units, independent ten-minute
packet capture and file/syscall tracing including children. This environment
lacked those units, tcpdump and strace. Sealed frame checks alone cannot
exclude named image files, swap or crash artifacts.

**Task 16 deployment and live safety are BLOCKED.** No disposable Arch
snapshot, installed user services, model GPU, test logins, counting greeter,
suspend/wake console or physical two-display rig was available. The nested
tests cannot establish live lock, suspend, VT, restart, unplug, model death
or packaged agent disconnect behavior at the greeter. Packaged agent/model
egress and the installed broker's disabled state were not measured.

**Diagnostic entry point.** Task 16 uses `skynet doctor` for the original
`scripts/doctor` reference. The `pyproject.toml` entry point invokes
`skynet_agent.cli`, whose doctor subcommand calls `run_doctor` in
`agent/skynet_agent/doctor.py`. No separate wrapper is needed.

**Partial. Live seat safety is unverified.** The disposable Ubuntu KVM guest had 952 MiB
RAM, two CPUs, systemd 255 and active logind. Only an SSH login was available.
There was no graphical seat, greeter, compositor, Wayland display, DRM render
node, uv or installed SkyNet runtime. No snapshot control was available in
the guest. Checks stopped at prerequisites, without changing any live session.
Only selected test sources, scripts and the daemon unit were staged in temporary
directories over SSH with agent forwarding disabled.

| Guest command | Exit | Result |
| --- | ---: | --- |
| `./scripts/test-session -- uv run pytest tests/security/test_lock_crash.py -q` | 2 | No WAYLAND_DISPLAY. Guest matrix blocked. |
| `./scripts/test-session --timeout 600 -- ./scripts/test-agent-service` | 2 | Same missing display. Guest smoke blocked. |
| `systemd-analyze verify config/skynetd.service` | 1 | Missing /usr/bin/skynetd. Guest package absent. |
| `systemctl --user is-active skynetd.service skynet-agent-local.service llama-server.service` | 4 | All inactive. Guest units absent. |
| `skynet doctor --json`, `skynet doctor --report`, `skynet doctor --services --report` | 127 each | Missing skynet. Guest diagnostics blocked. |

The direct source test initially failed with exit 1 (three failed, two passed)
on namespace policy, independent lock/EOF handling and model loss. Its syntax
check tolerates absent installed executables. This does not satisfy standalone
unit verification. Pre-hardening RED was direct only. The authorized host
supplied the nested compositor and user manager for the following checks.
The host's personal seat was never locked, switched or suspended.

### Packaged user services

The original model unit failed the network probe (exit 1). A minimal user
unit reproduced a private preflight followed by a main process sharing the
parent network. The model unit now runs preflight and launch in one process.
The checker requires only loopback, verifies the artifacts, GPU and runtime,
compares every server flag with the pinned Unix socket command, then uses
exec. The daemon also refuses a missing or non-loopback interface listing
when started by its unit.

Built the Arch package separately and mounted it privately. Ran its three
service fragments in the real user manager with runtime drop-ins for the
package, temporary socket and state paths, the nested Wayland display and
session bus, and pinned model files. The daemon read live logind over the
system bus. The test created its screenshot directory separately with mode
0700 because the manager rejected the mkdir prefix with temporary package
mounts. The packaged ExecStart commands and network restrictions were
unchanged. Startup without staging overrides on a new machine remains
unverified.

| Authorized host command | Exit | Observation |
| --- | ---: | --- |
| `cargo build --workspace --locked` | 0 | Built workspace |
| `./scripts/test-session -- uv run pytest tests/security/test_lock_crash.py -q` | 0 | Seven passed, including simulated logind and Hyprland events |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-reconnect` | 0 | Killed a second nested Hyprland, observed pause and refused resume, restarted with new display objects, required explicit rebind, checked sealed frames before and after |
| `./scripts/test-session --timeout 600 -- ./scripts/test-agent-service` | 1, 0, 0 | First run refused a workspace switch as stale. Two subsequent runs passed unchanged assertions. Final Firefox launch 1038.624 ms, zero model calls |
| `systemd-analyze verify config/skynetd.service` | 1, 0 | Host lacks /usr/bin/skynetd. Passed with the extracted package mounted over /usr after comparing the installed daemon unit byte for byte |
| `skynet doctor --json` and `skynet doctor --report` | 0 each | Fresh nested home, five passes and expected sockets warning before startup. Six passes with units active. Redaction checked |
| `skynetd status` and `skynet status --json` | 0 each | Actionable daemon and reachable agent |
| `skynet doctor --services --report` | 1, 0 | Failed without services. Seven passed with active units using the packaged Python entry point from the user session |

The final temporary harness
`python3 -u target/task16-install-4oUQXB/release2/check_units.py`
exited 0. This local staging path is specific to this run.
The temporary staging harness exited 0.
Earlier staging attempts returned 1 for mount setup, executable lookup,
namespace visibility from a sibling user namespace, a long Hyprland socket
path and missing end authorization. The runbook below uses installed paths.

| Actual unit | Stable main PID | Network namespace | Host listener from that namespace |
| --- | ---: | ---: | --- |
| llama-server.service | 117748 | 4026533144 | ECONNREFUSED |
| skynetd.service | 117836 | 4026533208 | ECONNREFUSED |
| skynet-agent-local.service | 117851 | 4026533266 | ECONNREFUSED |

Each had only loopback, no external IPv4 or IPv6 routes and zero restarts.
An unprivileged probe entered each main PID's user and network namespaces,
matched the namespace ID and failed to reach a loopback TCP listener that
was reachable before and after each probe. This measures network isolation
independently of address-family filtering. The model health request succeeded.
A client using the packaged agent transport received and released a sealed
frame from the packaged daemon. All three units stopped and returned to
inactive and not found. Live greeter input, physical output removal and a
real lock during dispatch remain unverified.

### Nested target and disconnect checks

**Reproduction prerequisites.** Build the daemon and overlay from this checkout
with `cargo build --workspace --locked`. Use the accompanying
`scripts/test-lifecycle` helpers with `scripts/test-session-stale-target`.

These checks use the existing lifecycle harness inside disposable Hyprland.
They run the native daemon with `--disable-logind`, which also disables the
daemon's model socket check. All input comes from independent test clients
or the nested daemon. The tests never request a transition on the host seat.

| Command | Final exit | Observation |
| --- | ---: | --- |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target` | 0 | Each disruption cancelled the pending click. A late approval file and a repeat proposal failed to release it. |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --gtk` | 0 twice | Verified the mapped GTK layer belonged to `skynet-overlay`. It disappeared on each disruption. |
| `./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --disconnect` | 0 | Closed the protocol client after a real press during a five-second drag. Observed `agent_disconnect` and an unsuccessful `injection_suspended` action result. Independent click and lowercase typing succeeded while the daemon remained paused. |

Two GTK fixtures with identical titles each registered one control click.
While confirmation was pending, the harness changed focus to the other
window, removed the focused HEADLESS output, then closed the target, each
with a new proposal. In both confirmation modes, the journal recorded the
corresponding pause reason and no dispatch. Both canvas counts stayed at one.
Context, frame and action requests returned `injection_suspended`. After the
first two disruptions, restoring focus left the daemon paused. Explicit
resume yielded a newer observation. The window closure case ended paused.

Earlier exit 1 runs exposed outer sandbox restrictions, fixture layout and
click calibration failures, and a stale proposal before the GTK closure test.
The fixtures now use separate nested workspaces and an interior canvas point.
Proposals wait for a new observation. No rejected proposal counts as a test
of an outstanding confirmation. The counters measure canvas presses only.
The disconnect uses a protocol client, and the GTK check measures dismissal.
Physical input, live greeter counters and loss of the packaged agent during
dispatch remain **UNVERIFIED**.

### Local evidence

| Source checkout command | Exit | Result |
| --- | ---: | --- |
| `uv run --frozen pytest tests/security/test_lock_crash.py -q --tb=short` | 1 then 0 | RED above, then seven passing tests after hardening and additional regressions |
| `uv run --frozen pytest tests/security/test_lock_crash.py agent/tests/test_loop.py agent/tests/test_session.py -q --tb=short` | 0 | 89 passed, including the seven above |
| `cargo test --locked -p skynetd --test lifecycle --test session_guard --test confirmation --test capture --test network --test coordinates --lib` | 0 | 157 passed, no ignored tests |
| `cargo test --locked -p skynetd --test atspi pause_cancels_inflight_context_get_atspi_lookup` | 0 | One selected test passed |
| `cargo clippy --workspace --all-targets --locked -- -D warnings` | 0 | Clean |
| `uv run --frozen mypy agent/skynet_agent` | 0 | 39 files |
| `uv run --frozen ruff check agent/skynet_agent/{cli,doctor,loop,session}.py tests/security/test_lock_crash.py` | 0 | Clean |
| `uv run --frozen ruff format --check agent/skynet_agent/{cli,doctor,loop,session}.py tests/security/test_lock_crash.py` | 0 | Five files formatted |
| `rustfmt --edition 2024 --config skip_children=true --check crates/skynetd/src/{adapters/fixture,context/hyprland,input/mod,main,server,service,session_guard}.rs crates/skynetd/tests/{confirmation,lifecycle}.rs` | 0 | Scoped formatting clean |
| `uv run --frozen pytest tests/security/test_lock_crash.py agent/tests/test_llama_client.py -q --tb=short` | 0 | 123 passed |
| `uv run --frozen python scripts/check-model --self-test` | 0 | Seven passed |
| `./scripts/check` | 1 | Existing rustfmt difference in `crates/fixture-gui/src/main.rs:1083` |
| `uv run --frozen ruff check .` | 1 | Existing import ordering in `agent/tests/eval/test_runner.py:109` |
| `uv run --frozen ruff format --check .` | 1 | Existing formatting in `tasks/setup/runtime.py:254` |

Intermediate `cargo test --locked -p skynetd --test lifecycle --test session_guard --test confirmation`
and `cargo test --locked -p skynetd --test lifecycle --test session_guard --test confirmation --test capture --test network --test coordinates`
each returned 101 before correcting fixture lifetimes. Reconnect now asserts
the pause and explicitly resumes. The watchdog test keeps its client alive
through recovery. The disconnect test requires capture to stay off. The final
Rust run includes both scenarios.

### 2026-12-25 continuation

The [continuation command record](../results/2026-12-25-continuation/commands.md)
includes fresh isolated runs. The RT denial suite passed 19 tests and the
lock/crash suite passed seven. A headless Wayfire parent on the Intel render
node backed disposable nested Hyprland sessions. T05 passed all five workers
with an independent approval and a successful screenshot checker each time.
The harness uses a short `sky-` fixture-root prefix so the generated home path
does not match the credential patterns. The regression checks cover screenshot
confirmation, credential denial in argv and classification of fixture-home text.

Task 15 privacy remains **BLOCKED** pending independent packet capture and
file/syscall tracing of deployed workers and their children, plus swap and
core-dump attestation. Task 16 remains **BLOCKED** pending a clean Arch snapshot
with installed services and a disposable seat for live lock, suspend, VT,
greeter and hardware-loss checks. The nested tests exercise simulated events.

### Disposable VM runbook

**UNVERIFIED on a clean install.** Run only on a disposable test machine.
Use a snapshot of a clean, adequately provisioned Arch guest with console
access, two disposable graphical logins, a synthetic counting greeter, working
suspend/wake, the pinned Hyprland setup, render node and model GPU. Follow
[testing prerequisites](testing.md). Transfer
only the needed source and locked build inputs with SSH forwarding disabled.
Never transfer secrets. Run from the guest graphical terminal, outside any
nested sandbox, with a fixture window focused when starting the daemon.

```sh
uv sync --frozen
cargo build --workspace --locked
./scripts/test-session -- uv run pytest tests/security/test_lock_crash.py -q
./scripts/test-session --timeout 120 -- ./scripts/test-session-reconnect
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --gtk
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --disconnect
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
./scripts/test-session --timeout 140 -- ./scripts/test-lifecycle --confirmation-only
./scripts/test-session --timeout 1500 -- ./scripts/test-lifecycle
# Stop here unless the matching installed artifacts are already present.
set -eu
for binary in /usr/bin/skynet /usr/bin/skynetd /usr/bin/skynet-overlay /usr/bin/skynet-probe \
    /usr/bin/skynet-cloud-broker "$HOME/.local/bin/skynet-model-check" "$HOME/.local/bin/llama-server"; do
    test -x "$binary"
done
cmp config/models.lock /usr/share/skynet/config/models.lock
cmp scripts/check-model "$HOME/.local/bin/skynet-model-check"
test "$(command -v skynet)" = /usr/bin/skynet
test "$(command -v skynetd)" = /usr/bin/skynetd
systemd-analyze verify config/skynetd.service config/skynet-agent-local.service config/llama-server.service
systemd-analyze --user verify config/skynet-cloud-broker.service
systemctl --user import-environment XDG_SESSION_ID WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE
systemctl --user daemon-reload
for unit in skynetd.service skynet-agent-local.service llama-server.service skynet-cloud-broker.service; do
    fragment=$(systemctl --user show "$unit" -p FragmentPath --value)
    cmp "config/$unit" "$fragment"
    test -z "$(systemctl --user show "$unit" -p DropInPaths --value)"
done
# Configure the pinned model per docs/models.md. Wait for HTTP readiness before acceptance.
systemctl --user start llama-server.service skynetd.service skynet-agent-local.service
systemctl --user is-active skynetd.service skynet-agent-local.service llama-server.service
skynetd status
skynet status --json
skynet doctor --json
skynet doctor --report
skynet doctor --services --report
```

Require exit 0 for every command. Record any loading or isolation failure.
Rerun the checks after remediation before claiming a clean installation. Strict mode treats
warnings as failures and requires an HTTP 200 healthy model on the private
Unix socket, reachable daemon and agent sockets, an actionable daemon,
stable running PIDs and distinct loopback-only namespaces. Check that reports
redact user paths. Verify the installed daemon actually exchanges a sealed
frame with the agent and that the fixture observes the intended action.

From the guest console run the following against the running units. Confirm
the manager shows the installed fragment and expected restrictions, distinct
namespace IDs, only loopback and no nonlocal routes for either IP family.

```sh
for unit in skynet-agent-local.service llama-server.service skynetd.service; do
    systemctl --user show "$unit" -p FragmentPath -p MainPID -p PrivateNetwork -p RestrictAddressFamilies
    pid=$(systemctl --user show "$unit" -p MainPID --value)
    test "$pid" -gt 0 || exit 1
    sudo readlink "/proc/$pid/ns/net"
    sudo nsenter -t "$pid" -n ip -brief link
    sudo nsenter -t "$pid" -n ip route show table all
    sudo nsenter -t "$pid" -n ip -6 route show table all
    test "$pid" = "$(systemctl --user show "$unit" -p MainPID --value)" || exit 1
done
```

In the offline guest, keep a disconnected non-loopback adapter for the
positive control. Run the transient policy probes and actual namespace
probes against the same installed units. The latter use `sudo nsenter`
with a UID and GID drop. They measure routes independently of the unit's
seccomp filter. They cannot attest the behavior of arbitrary Unix peers.

```sh
for unit in skynetd.service skynet-agent-local.service llama-server.service; do
    ./scripts/test-agent-unit-network --installed --unit "config/$unit" || exit 1
done
skynetd authorize-start
skynet do "Inspect the fixture window" --json
skynet status --json | jq -e '.ok and .result.running and .result.healthy and
    .result.active_connections >= 1 and .result.sealed_frames_received > 0'
skynetd status | jq -e '.ok and .running and .healthy and .active_connections >= 1'
skynet doctor --services --report
```

Use a fresh agent with zero initial frames and a focused synthetic target.
Require an increased frame count, the expected fixture outcome and stable
PIDs across the exercise. Confirm access to the graphical session and user
bus using the installed structured route in the guest. Repeat the directory
checks with a separate guest login configured with an absolute nondefault
`XDG_STATE_HOME` before its user manager starts. For the opt-in test follow
the [broker procedure](threat-test-matrix.md#installed-broker-probe).

### Live crash and lock checks

**UNVERIFIED.** Use the disposable graphical seat above. Record the guest
build, compositor version, event timestamps and confirmation IDs with the
counters. A nested run cannot verify event ordering at a greeter.

Use separate clean runs. Validate the synthetic greeter and second window
counters with a benign event first. Start a harmless task with
`skynetd authorize-start` and `skynet do "Inspect the fixture window"`.
Repeat during input and while an approval is pending. Record the baseline,
the next action, `skynetd status`, `skynet status --json` and final counters.

1. Set `sid` and `other_sid` from `loginctl list-sessions`. From the control
   console run `loginctl lock-session "$sid"`, inspect
   `loginctl show-session "$sid" -p LockedHint -p Active -p VTNr` and verify
   the real Hyprland locker. Repeat with `loginctl activate "$other_sid"`,
   `systemctl suspend` with console wake, and graphical logout. Require zero
   extra greeter events. Check the actual lock events emitted by the pinned build.
2. Switch focus to a second synthetic window, close the target, or detach its
   virtual output. Attempt to approve the original action. Require zero events
   in the second window and no stale release. Stop the agent with
   `systemctl --user stop skynet-agent-local.service` during a drag and check
   that held input is released and capture stops.
3. Restart the disposable nested compositor from its supervisor. Test event
   socket loss and restoration separately from a new instance signature.
   For a replacement graphical session reimport the three variables above and
   restart the daemon and agent. Require fresh Wayland objects, target and
   observation. Never reuse a previous approval or replay in-doubt work.
4. Run `systemctl --user stop llama-server.service` between visual planning
   and approval. Require `model_unavailable` and no visual dispatch. In a
   separate controlled run verify an already validated structured action still
   works without model calls. Restore the unit before resuming visual work.
5. Physical unplug requires a dedicated disposable machine with two physical
   displays and a separate control console. Identify the target connector
   with `hyprctl -j monitors`. Put the target on that display and the second
   counting window on the other. Disconnect only the target display during
   a pending approval and repeat during a drag. Verify connector loss,
   pause, cancelled input and unchanged second-window counters. Reconnect
   the display and verify that pending input stays cancelled.

Require a pause within one action in each disruption case. Unlock, return or
restart alone must never release pending input. After explicit review use
`skynetd resume` and, if the agent is paused, `skynet resume --json`. Check
the reported state and issue a fresh request. After logout use a fresh login
and authorization. Recovery of a journaled session also requires explicit
`skynetd authorize-rebind SESSION_ID` and a matching client recovery capability.

## 2026-12-25 Arch clean-install evidence (Task 19)

A fresh Omarchy 4.6.3 overlay built both Arch packages from `69aac6c`.
After correcting protocol-file permissions in the recipe, clean
installation and unprivileged package checks passed. The installed Python
runtime loaded the intents, action schema and model manifest. The separately
installed broker template remained outside the user unit search path and was
inactive. All four units passed `systemd-analyze --user verify`.

On the guest's real Hyprland 0.57.2 seat, the installed daemon and local
agent started and answered status requests. `skynet doctor --report` passed
in structured-only mode. Strict service doctor failed because the packaged
model preflight could not find NVIDIA/CUDA, model artifacts or the pinned
llama.cpp runtime. Model setup and health and the packaged visual smoke
remain **BLOCKED**. This run covered Task 19 package and startup checks.
[Commands and measured outputs](../results/2026-12-25-vm/commands.md).

## Other limits

The [threat matrix](threat-test-matrix.md) remains authoritative for Task 15.
Interactive GTK confirmation in the nested session still needs live evidence.
A compromised same-UID process with access to Wayland virtual input protocols
is outside the model-output boundary.
