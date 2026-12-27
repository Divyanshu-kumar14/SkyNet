# Phase 3.3 stabilization baseline

The starting revision was `902a631` (0.1.1). Checks ran on 2026-12-27 in
isolated Wayland sessions with Hyprland 0.57.2 and kernel 7.4.0-6-cachyos-bore.

## Forced-kill input

An earlier isolated suite timed out waiting for the first pre-kill Notes edit.
The unpatched live-input fixture subsequently passed all 50 trials. The
pre-kill check issued a click, Ctrl+A and text from three separate clients
without waiting for focus. A successful client response confirms submission.
The prior timeout captured too little fixture state to identify which event
failed to reach Notes.

The pre-kill check now uses the lifecycle probe. It waits for the fixture
window to be focused, allows keyboard focus to settle, and verifies a unique
lowercase edit from an independent keyboard client. The post-kill probe still
requires a fresh edit and exactly one independent canvas click. Both checks
retain the four-second assertion deadline. The patched isolated fixture
passed 50 held-drag SIGKILL trials with a slowest recovery check of 0.410 s.

## Isolation and security

Three consecutive isolated security runs exited successfully. Each passed
113 Python cases and 97 Rust cases, with 50 held-drag and 50 held-Ctrl
SIGKILL trials. The Python cases cover RT-01 through RT-17. The input
probes detected zero stuck keys or buttons. The live policy checks reported
zero additional input beyond their positive controls. The worst held-drag
recovery was 0.413 s. The workspace check also passed, including all 957
Python tests.

The sensitive-memory fixture declined capture because active swap could
not be verified as encrypted. Deployed user-unit isolation, live logind,
packet and syscall auditing, and deployed core-dump protection remain open.
See the [threat-test matrix](threat-test-matrix.md) for the scope of the
RT-01 through RT-17 checks.

```bash
./scripts/check
for run in 1 2 3; do
    ./scripts/test-session --timeout 600 -- ./scripts/test-security || exit $?
done
```

## Runtime checks

The release daemon passed 50/50 lifecycle forced-kill trials and showed zero
descriptor growth over 100 connection cycles. Real GTK confirmation passed.
The stale-target fixture verified cancellation without dispatch after focus
changes, monitor removal and window closure using both confirmation modes.
Disconnect during a held drag released input and allowed independent clicking
and typing.

The independent stop chord passed 20/20 trials across alternating fixture
windows. The slowest observed interrupt-to-last-input time was 10.417 ms.
The harness exercises the real binding from an independent Wayland client.

Two serial native smoke runs passed all eight scenarios each. Both
agent-service runs passed, including doctor and Firefox launch with zero
model calls. The earlier stale-target, screencopy timeout and confirmation
failures did not recur in these integration runs.

The release capture gate passed both 60-second samples at 12 fps. The window
p95 was 18.36 ms and the monitor p95 was 18.57 ms against the 20 ms target.
Fresh requests completed in 257 ms and 258 ms against the 300 ms deadline.

```bash
cargo build --workspace --locked
cargo build --release --locked -p skynetd -p skynet-overlay
./scripts/test-session --timeout 1500 -- \
    env SKYNETD_BIN="$PWD/target/release/skynetd" ./scripts/test-lifecycle
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --disconnect
./scripts/test-session --timeout 120 -- ./scripts/test-session-stale-target --gtk
./scripts/test-session --timeout 400 -- ./scripts/test-stop
for run in 1 2; do
    ./scripts/test-session --timeout 240 -- ./scripts/test-native || exit $?
    ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service || exit $?
done
./scripts/test-session --timeout 240 -- ./scripts/test-capture
```

## Package migration

Both Arch packages built as 0.1.1-1. In a fresh Omarchy qcow2 overlay with
guest egress disabled, `pacman -U` installed the two local 0.1.0-1 archives,
upgraded both packages to 0.1.1-1, and rolled back both packages to 0.1.0-1. Each
transaction was verified with `pacman -Q`, `skynet --version`, and a
byte-for-byte comparison of the user's YAML. The daemon SHA-256 changed on
upgrade and returned to its original value on rollback. This migration check
covered package state and the packaged CLI. Installed service startup was
outside the migration check.

To repeat, build the packages from `packaging/` with `makepkg --noconfirm`.
Use a fresh Arch guest with the runtime dependencies and install each pair
with `pacman -U` in the order above. Save the original daemon checksum and
configuration before upgrading. See [release instructions](release.md).

## Dependency review

- Pillow 13.0.0 remains locked. The moderate ImageMath availability advisory
  lists no patched version. A search of `agent/` and `crates/` found no
  ImageMath calls or imports. [Pillow advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
- The previously flagged `zvariant`, `zbus_names`, and `zvariant_derive`
  packages are absent from the current `Cargo.lock`. The locked tree shows
  `skynetd` using `zbus` 6.9.0.
  [RustSec 0370](https://rustsec.org/advisories/RUSTSEC-2026-0370.html),
  [RustSec 0371](https://rustsec.org/advisories/RUSTSEC-2026-0371.html),
  [RustSec 0372](https://rustsec.org/advisories/RUSTSEC-2026-0372.html)
