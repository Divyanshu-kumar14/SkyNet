# Dependency vulnerability scan

## Batch 2 lockfile review (2026-12-24)

Ran `~/go/bin/osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
with OSV-Scanner 2.7.1 (osv-scalibr 0.5.3). Exit 1. The scan found
four advisories affecting four packages, one medium and three of unknown
severity. The scanner listed no fixed versions.

| Lockfile | Packages scanned | SHA-256 |
|---|---:|---|
| Cargo.lock | 152 | `25be5900df54551eee1f75a088d54f373be9efb5a6f4b6bb87d3d2f61e1c8b01` |
| uv.lock | 47 | `2d090a0c02ebd1f14a6e1c53cd751bc86ef4c6ff40a501b0cc18c431ad9be3a4` |

| Locked package | Advisory | Severity |
|---|---|---|
| pillow 13.0.0 | [GHSA-rr9w-vmjp-9cg9](https://osv.dev/GHSA-rr9w-vmjp-9cg9) | Medium (5.7) |
| zbus_names 4.3.5 | [RUSTSEC-2026-0371](https://osv.dev/RUSTSEC-2026-0371) | Unknown |
| zvariant 5.15.1 | [RUSTSEC-2026-0370](https://osv.dev/RUSTSEC-2026-0370) | Unknown |
| zvariant_derive 5.15.1 | [RUSTSEC-2026-0372](https://osv.dev/RUSTSEC-2026-0372) | Unknown |

The Python lock now targets only Python 3.14. This scan includes the current
speech dependencies. No dependencies were added for Batch 2. All four findings
remain open. Recheck both locks when fixes become available.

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

## Task 13 / P3 (AT-SPI provider `zbus` dependencies scanned; 2026-12-22)

- Date: 2026-12-22
- Tool: `osv-scanner` 2.7.1 (osv-scalibr 0.5.3)
- Command: `/home/rtx/go/bin/osv-scanner scan source -L Cargo.lock -L uv.lock -f table`
- Result: **exit 1 — 4 advisories reported (0 Critical, 0 High, 1 Medium, 0 Low, 3 Unknown); 0 fixed versions available**
- Scanned packages: 152 from `Cargo.lock` (includes the AT-SPI `zbus` 5.x dependency chain), 29 from `uv.lock`
- Findings and review:
  - `GHSA-rr9w-vmjp-9cg9` (`pillow` 13.0.0, PyPI, CVSS 5.7): integer division/modulo in `ImageMath` can trap on `INT32_MIN / -1` from a crafted TIFF. No fixed release is listed yet. This project does not call `ImageMath` division/modulo; Pillow is used for screenshot decode/diff/crop/resize. Track for upgrade when a patched release is available.
  - `RUSTSEC-2026-0371` (`zbus_names` 4.3.5), `RUSTSEC-2026-0370` (`zvariant` 5.15.1), `RUSTSEC-2026-0372` (`zvariant_derive` 5.15.1): informational "unmaintained standalone crate" advisories; the crates were merged into `zbus` 6.0.0 (`names`/`wire` modules and derive macros). These are not runtime vulnerabilities. The AT-SPI provider currently compiles against `zbus` 5.19.0; migrating to `zbus` 6 is a separate follow-up.
- Output:

```text
Starting filesystem walk for root: /
Scanned /home/rtx/github/SkyNet/Cargo.lock file and found 152 packages
Scanned /home/rtx/github/SkyNet/uv.lock file and found 29 packages
End status: 0 dirs visited, 2 inodes visited, 2 Extract calls, 5.676296ms elapsed, 5.676364ms wall time

Total 4 packages affected by 4 known vulnerabilities (0 Critical, 0 High, 1 Medium, 0 Low, 3 Unknown) from 2 ecosystems.
0 vulnerabilities can be fixed.

+-------------------------------------+------+-----------+-----------------+---------+---------------+------------+
| OSV URL                             | CVSS | ECOSYSTEM | PACKAGE         | VERSION | FIXED VERSION | SOURCE     |
+-------------------------------------+------+-----------+-----------------+---------+---------------+------------+
| https://osv.dev/GHSA-rr9w-vmjp-9cg9 | 5.7  | PyPI      | pillow          | 13.0.0  | --            | uv.lock    |
| https://osv.dev/RUSTSEC-2026-0371   |      | crates.io | zbus_names      | 4.3.5   | --            | Cargo.lock |
| https://osv.dev/RUSTSEC-2026-0370   |      | crates.io | zvariant        | 5.15.1  | --            | Cargo.lock |
| https://osv.dev/RUSTSEC-2026-0372   |      | crates.io | zvariant_derive | 5.15.1  | --            | Cargo.lock |
+-------------------------------------+------+-----------+-----------------+---------+---------------+------------+
```
