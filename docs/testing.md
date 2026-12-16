# Testing and disposable session isolation

## Fast checks

`./scripts/check` runs the locked Rust/Python build and test lanes:

- `uv lock --check`
- `cargo fmt --all --check`
- `cargo build --workspace --locked`
- `cargo clippy --workspace --all-targets --locked -- -D warnings`
- `cargo test --workspace --locked`
- `uv run --frozen ruff check .`, `ruff format --check .`
- `uv run --frozen mypy agent/skynet_agent`
- `uv run --frozen pytest -q`

GUI and security tests that need a display are run through the disposable test
session rather than the interactive desktop. `tests/isolation/test_harness.py`
uses the session's `--sandbox-only` mode and can run anywhere the isolation
primitives (`bwrap` and unprivileged user namespaces) are available.

## Disposable test session

`scripts/test-session` creates a short-lived session root under `/tmp`
(`/tmp/sk-XXXXXX`, so Unix sockets remain below the socket path limit) and runs
the requested command with:

- a fresh user namespace mapping the invoking user to disposable UID/GID
  `1001`/`1001`;
- isolated mount, PID, network, IPC, UTS and cgroup namespaces via `bwrap`;
- a separate fixture `HOME`, `XDG_RUNTIME_DIR`, state directory and cleared
  environment built from scratch (no inherited host `HOME`, Wayland display,
  Hyprland signature, D-Bus address or credentials);
- a loopback-only network namespace: loopback is up and external connections
  have no route;
- read-only system trees (`/usr`, `/etc`, symlinked system libraries, `/proc`,
  `/dev`) and a read-only bind of the repository for running test tooling;
- a read-only external sentinel tree outside the fixture `HOME`; the host
  computes its manifest before and after the run and fails if anything changed;
- a generated `skynet-session.json` marker with
  `SessionGuard { runtime_dir, home, uid, compositor_pid, sentinel_root }`
  stored in the private runtime directory;
- host-side timeout enforcement with process-group/PID-namespace teardown;
  timeout returns status `124` and removes the session root after all processes
  are killed and reaped.

`scripts/session-preflight.py` is run before any task script and again by the
fixture itself. It refuses a missing/forged marker, a fixture `HOME` that does
not match the marker, writable or unsafe paths/sentinels, a state directory
that resolves outside `HOME` (including symlink escapes), broad permissions,
wrong ownership, credential environment variables, and non-separate
`HOME`/`XDG_RUNTIME_DIR`. Checks resolve paths rather than trusting environment
strings alone. `scripts/test-session` also refuses to start the fixture if a
precondition fails.

## Nested compositor mechanism (pinned Hyprland 0.57.2)

The supported mechanism for this pinned compositor is **nested Hyprland using
Aquamarine's Wayland backend**, not Hyprland's headless-only backend:

- Hyprland 0.57.2's Lua fixture config is copied read-only into the session and
  selected with `HYPRLAND_CONFIG`. It disables autoreload and permissions and
  configures a preferred monitor. The isolated `HOME`/`XDG_CONFIG_HOME` means no
  user configuration is inherited.
- The isolated runtime directory is fresh (short path requirement for
  `hypr/<signature>/.socket2.sock`). Hyprland generates a new isolated
  `HYPRLAND_INSTANCE_SIGNATURE`; the inherited interactive
  `HYPRLAND_INSTANCE_SIGNATURE` is explicitly cleared and never reused.
- Hyprland's Aquamarine backend connects to the existing host Wayland socket,
  which is bound read-only at its original path inside the sandbox, and uses a
  bound DRM render node (`/dev/dri/renderD*`). A minimal synthetic
  `/etc/passwd`/`/etc/group` entry for UID/GID 1001 is provided inside the
  sandbox so session D-Bus can resolve the disposable user.
- The session starts a private `dbus-daemon` with a minimal session config and
  its own socket in the isolated runtime directory. The bus address is passed
  to Hyprland and the fixture command; no host session bus is used.
- The launcher waits for both the nested Wayland socket and the Hyprland
  command socket, writes the marker with the nested compositor PID, runs
  preflight, then starts the command with `WAYLAND_DISPLAY`,
  `HYPRLAND_INSTANCE_SIGNATURE` and `GDK_BACKEND=wayland` set to the nested
  session.
- Cleanup terminates Hyprland and the private bus; a timeout kills the whole
  PID namespace and reaps the process tree before returning `124`.

The pinned Hyprland build's headless-only Aquamarine path was rejected here
because Aquamarine 0.16.0's headless backend reports no allocator/`drmFD` on
this host (`CBackend::create() failed`). The nested Wayland path starts
reliably and produces a real nested Wayland socket and private bus. On a fully
headless CI host without a host Wayland session, run the native GUI suite in a
dedicated test VM session (the documented fallback); the fast check lane does
not require Hyprland or GTK runtime display access.

## GTK4 fixture

`crates/fixture-gui` is a non-installed GTK4 fixture application. It accepts
`--scenario basic|unicode|menus|canvas|mail|shop|dialog`, refuses to start
unless the session guard and preflight invariants hold, and writes only
`state.json` inside `$SKYNET_FIXTURE_STATE_DIR`. The fixture exposes labelled
buttons, text fields, a menu button/popover, a slider, a drawing-area canvas
target and a modal dialog, with deterministic JSON end state:

```json
{
  "scenario": "basic",
  "window_title": "SkyNet Fixture — basic",
  "window_present": true,
  "buttons": ["Primary", "Secondary", "Confirm"],
  "click_counts": {},
  "fields": {"Name": "Fixture User", "Notes": ""},
  "menu": {"items": ["Option A", "Option B", "Option C"], "selected": "Option A"},
  "slider": 50,
  "canvas": {"width": 320, "height": 180, "target": "center-circle", "click_count": 0, "last_click": null},
  "dialog": {"visible": false, "confirmed": false, "message": "Fixture confirmation"},
  "actions": []
}
```

`tests/isolation/fixture-home` is copied into the disposable fixture `HOME` and
contains the fixture Hyprland Lua config plus deterministic GTK settings.
`tasks/fixtures/basic.yaml` declares the basic fixture task without referring to
the host user session.

## Native GUI gate

Build the workspace first (or run `./scripts/check`) so
`target/debug/fixture-gui` exists, then run:

```bash
./scripts/test-session -- ./scripts/test-native
```

`scripts/test-native` verifies the session guard/preflight, nested Wayland
socket, isolated Hyprland command socket and private bus; confirms the fixture
refuses to start without the marker; and launches every fixture scenario,
checking deterministic JSON state and cleanup.

## Protocol probe

Build the workspace first so `target/debug/skynet-probe` exists, then inspect
the compositor's actual advertised globals inside the disposable session:

```bash
./scripts/test-session -- ./target/debug/skynet-probe
```

The probe is read-only: it reads `wl_registry` global names and versions and
never binds an input protocol or injects an event. Exit codes are `0` when both
native-input globals are present, `2` when the registry cannot be read, and `3`
when `zwlr_virtual_pointer_manager_v1` or
`zwp_virtual_keyboard_manager_v1` is missing. The same
`Capabilities::require_native_input` gate is exposed for the daemon startup
path; a session missing native input must refuse to start.
