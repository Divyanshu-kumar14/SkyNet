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

Re-run whenever dependencies change. Review any reported advisory against the
pinned versions before upgrading; do not auto-ignore findings.
