# Troubleshooting

- **The daemon fails at startup.** Check `skynet doctor --report` in the Hyprland session and verify that the user service manager has the current Wayland display and compositor signature. Restart the services after changing sessions.
- **Session start denied.** Authorize one new session with `skynetd authorize-start` before the first instruction. A stopped or locked session requires explicit user intervention. Review incomplete journal entries before retrying consequential work.
- **Visual mode unavailable.** Verify the pinned runtime, weights, projector and GPU using `skynet-model-check`. Inspect `journalctl --user -u llama-server.service`. The agent connects through `$XDG_RUNTIME_DIR/skynet/llama.sock`.
- **Input protocols missing.** Check the supported profile in [compatibility.md](compatibility.md). Granting device access cannot supply missing compositor protocols.
- **No response from the CLI.** Inspect `systemctl --user status skynetd skynet-agent-local` and the runtime socket directory. Use `skynet-stop` for the independent stop path.
