# SkyNet agent notes

The global Codex context-discipline rules apply here as well.

## Efficient exploration

- Several reference files are large: `IMPLEMENTATION.md` (~614 lines), `EVALUATION.md`,
  `SAFETY.md`, `PROBLEMS.md`, `docs/testing.md` (~50 KB), and `scripts/test-*` (20-70 KB each).
  Never dump them wholesale. Locate headings/hits with `rg -n` first, then read narrow line ranges
  with `sed -n 'a,bp'`.
- Targeted commands before broad sweeps:
  - Fast checks: `./scripts/check` (send full output to `/tmp/skynet-check.log`, show tail + exit code).
  - Targeted Python: `uv run --frozen pytest <path> -q --tb=short`.
  - Targeted Rust: `cargo test --locked -p <crate> <test>`, plus
    `cargo clippy --workspace --all-targets --locked -- -D warnings` when Rust changed.
  - GUI/isolation harness: `./scripts/test-session -- ./scripts/test-native`; see `docs/testing.md`
    for the authoritative test commands and requirements.
- Keep repeated run logs in `/tmp/skynet-*.log` and inspect them with `rg`/`tail`; do not paste
  whole logs into the conversation.

## Correctness

- The repo may contain extensive uncommitted work: check `git status --short` before editing and
  never revert, overwrite, or discard unrelated changes.
- Match `docs/testing.md` and `IMPLEMENTATION.md`; run focused checks for changed paths and report
  exact commands and results.
- Keep `.env*` and credentials out of commands and outputs.
