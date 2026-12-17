# Dependency vulnerability scan

## Task 1

- Date: 2026-12-16
- Tool: `osv-scanner` v2.7.1 (osv-scalibr 0.5.3, commit 02f96a40691c2d155fdda799af436e111231e365)
- Command: `osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 0 — No issues found**
- Scanned packages: 14 from `Cargo.lock`, 26 from `uv.lock`
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 14 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 26 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 2.752157ms elapsed, 2.752238ms wall time

No issues found
```

## Task 2 (GTK4 fixture dependencies added)

- Date: 2026-12-16
- Tool: `osv-scanner` v2.7.1 (osv-scalibr 0.5.3, commit 02f96a40691c2d155fdda799af436e111231e365)
- Command: `osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 0 — No issues found**
- Scanned packages: 72 from `Cargo.lock`, 26 from `uv.lock`
- New dependencies scanned: the `gtk4` 0.11.5 bindings and their locked transitive crates (`gtk4-sys`, `gdk4`, `gsk4`, `glib`, `gio`, `cairo-rs`, `pango`, `graphene-rs`, `gdk-pixbuf`, and system-deps/build helpers).
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 72 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 26 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 2.263284ms elapsed, 2.263284ms wall time

No issues found
```

## Task 3 (Wayland probe and frame registry dependencies added)

- Date: 2026-12-16
- Tool: `osv-scanner` v2.7.1 (osv-scalibr 0.5.3, commit 02f96a40691c2d155fdda799af436e111231e365)
- Command: `osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 0 — No issues found**
- Scanned packages: 84 from `Cargo.lock`, 26 from `uv.lock`
- New dependencies scanned: `rustix` 1.1.6 (`fs`/`mm` features for `memfd_create`, seals, `mmap`), `wayland-client` 0.31.15 and its locked Smithay transitive crates (`wayland-backend` 0.3.17, `wayland-scanner` 0.31.11, `wayland-sys` 0.31.11, `quick-xml`, `cc`, `find-msvc-tools`, `shlex`). No system `libwayland` feature is enabled; the pure-Rust client backend is used.
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 84 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 26 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 2.511497ms elapsed, 2.511528ms wall time

No issues found
```

Re-run whenever dependencies change. Review any reported advisory against the
pinned versions before upgrading; do not auto-ignore findings.

## Task 5 (virtual keyboard xkbcommon dependency added)

- Date: 2026-12-16
- Tool: `osv-scanner` 2.7.1 (osv-scalibr 0.5.3)
- Command: `~/go/bin/osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 0 — No issues found**
- Scanned packages: 89 from `Cargo.lock`, 26 from `uv.lock`
- New dependencies scanned: `xkbcommon` 0.9.0 (default features disabled; links system `libxkbcommon`) and its locked transitive dependencies (`xkeysym` 0.2.1, `libc` if not already present). Fast CI installs `libxkbcommon-dev`; local Arch requires the existing `libxkbcommon` package.
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 89 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 26 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 2.914808ms elapsed, 2.914849ms wall time

No issues found
```

## Task 9 (declarative YAML intent loader `pyyaml` dependency added)

- Date: 2026-12-17
- Tool: `osv-scanner` 2.7.1 (osv-scalibr 0.5.3)
- Command: `/home/rtx/go/bin/osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 0 — No issues found**
- Scanned packages: 96 from `Cargo.lock`, 28 from `uv.lock`
- New dependencies scanned: `pyyaml` 6.0.5 and `types-pyyaml` 6.0.12.20261217 (`tasks/intents.yaml` declarative intent loader with `yaml.safe_load` only; zero Rust crate additions).
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 96 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 28 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 3.522368ms elapsed, 3.522402ms wall time

No issues found
```
