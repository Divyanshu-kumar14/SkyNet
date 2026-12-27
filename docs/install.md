# Install on Arch Linux

Build from the repository with the locked Rust toolchain, Python 3.14, uv, `base-devel`, GTK4, `gtk4-layer-shell`, Hyprland, `grim`, `libxkbcommon`, and `systemd` installed.

```sh
cd packaging
makepkg
sudo pacman -U ./skynet-0.1.0-1-x86_64.pkg.tar.zst
```

The build sets `PYTHONDONTWRITEBYTECODE=1` and `PYTHONNOUSERSITE=1`, clears staging directories before each build, compiles release Rust binaries with `--locked`, exports frozen hash-pinned Python wheels from `uv.lock`, and builds the local wheel with `--no-sources`. The built package does not depend on your repository `.venv` or home directory.

## Package layout and footprint

- `skynet` installs native binaries in `/usr/bin/`, a private Python runtime with local speech support in `/usr/lib/skynet/agent/`, user units in `/usr/lib/systemd/user/`, configuration and tools in `/usr/share/skynet/`, and documentation in `/usr/share/doc/skynet/`. License notices, including bundled `av.libs/` codecs, are in `/usr/share/licenses/skynet/`.
- `skynet-cloud-broker` (optional): installs `/usr/bin/skynet-cloud-broker` and an inactive template at `/usr/share/skynet/cloud/skynet-cloud-broker.service`. It never installs or enables a systemd unit automatically.
- Model weights and `llama.cpp` runtime are separate user-owned downloads outside the package.

## First run (from a Hyprland session)

Run these commands as your own user:

```sh
systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE
systemctl --user daemon-reload
systemctl --user start skynetd.service skynet-agent-local.service
skynet doctor --report
skynetd authorize-start
skynet do "open firefox on workspace 2"
skynet stop
```

### Desktop assistant

Open **SkyNet Assistant** from the application launcher or run `skynet-overlay --assistant`. To opt in to **Super+Alt+A** (chosen to avoid Omarchy's `Super+Space` menu and `Super+Shift+A` / `Super+Ctrl+Shift+A` bindings), add this line to `hyprland.lua` and reload Hyprland.

```lua
dofile("/usr/share/skynet/config/skynet-hyprland.lua")
```

For the independent emergency shortcut, bind `hl.dsp.global("skynet:stop")` if it is absent from your Hyprland config (default `SUPER + SHIFT + SPACE` conflicts with Omarchy's `Toggle top bar`; `SUPER + ALT + SHIFT + SPACE` is free in Omarchy's defaults). Start the broadcaster with `systemctl --user start skynet-stop.service` after importing the session environment. The assistant also has an **Emergency stop** button.

Press **Enter** to ask the local model or choose **Run task** to use the desktop runtime. **Escape** dismisses the panel. The microphone starts only when you choose **Start microphone**. On the supported Hyprland desktop, an active listening session continues in a compact indicator when the panel is hidden. Use **Mute** to release the microphone or **Open SkyNet** to return to the panel. The microphone also releases on runtime stop or agent disconnect. The voice stop command is "SkyNet emergency stop"; use the independent shortcut or button whenever recognition is uncertain. For streaming transcription, install PipeWire tools and fetch the pinned model with `skynet-fetch-voice-model --model streaming-zipformer-en-2023-06-26 --yes`. **Read aloud** uses optional `espeak-ng`.

To revise an active planned task, enter its replacement instructions in the prompt field and choose **Revise** on that task's row. The runtime rejects stale revisions and waits for the old execution generation to stop before continuing.

See the [Phase 3.1 report](phase-3.1-report.md) for settings behavior and validation.

### Optional local visual model setup

1. Build and install the pinned `llama.cpp` runtime described in [models.md](models.md) at `~/.local/bin/llama-server`.
2. Inspect the locked download plan without touching the network: `skynet-setup-models --dry-run`.
3. Download, verify, and start the local model service: `skynet-setup-models --yes`.

`skynet-setup-models --yes` verifies `XDG_RUNTIME_DIR`, the pinned `llama-server` commit, `nvidia-smi` GPU visibility, and free disk space **before** downloading weights. Keep `~/.local/share/skynet/models` as a real directory (not a symlink), because `skynet-model-check` rejects symlinked directories. `llama-server.service` already sets `SKYNET_MODELS_DIR=%h/.local/share/skynet/models`, so no systemd drop-in override is needed. Readiness is checked over `$XDG_RUNTIME_DIR/skynet/llama.sock`.

## Upgrade

```sh
cd packaging
makepkg -f
sudo pacman -U ./skynet-0.1.0-1-x86_64.pkg.tar.zst
systemctl --user daemon-reload
systemctl --user restart skynetd.service skynet-agent-local.service
systemctl --user try-restart llama-server.service
skynet doctor --services
```

If an earlier install created `~/.config/systemd/user/llama-server.service.d/10-skynet-models.conf`, remove that redundant drop-in and run `systemctl --user daemon-reload` so `skynet doctor` reports a clean unit fragment.

## Rollback and uninstall

To roll back to a previous package version cached by pacman:

```sh
sudo pacman -U /var/cache/pacman/pkg/skynet-<prev>-x86_64.pkg.tar.zst
systemctl --user daemon-reload
systemctl --user restart skynetd.service skynet-agent-local.service
```

To remove SkyNet:

```sh
systemctl --user disable --now skynet-agent-local.service skynetd.service llama-server.service
sudo pacman -Rns skynet
```

If `skynet-cloud-broker` was installed, include it in `pacman -Rns`. User model files (`~/.local/share/skynet`), audit state (`~/.local/state/skynet`), configuration (`~/.config/skynet`), and screenshots (`~/Pictures/SkyNet`) are intentionally preserved.
