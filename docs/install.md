# Install on Arch Linux

Build from the repository with the locked Rust toolchain, Python 3.14, uv, base-devel, GTK4, gtk4-layer-shell, Hyprland and libxkbcommon installed.

```sh
cd packaging
makepkg
sudo pacman -U ./skynet-0.1.0-1-x86_64.pkg.tar.zst
```

The main package installs the native binaries and a private Python runtime. The optional broker package contains its own launcher and an inactive unit template. The model weights and llama.cpp runtime are separate downloads.

From the Hyprland session, run these commands as your own user.

```sh
systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE
systemctl --user daemon-reload
systemctl --user start skynetd.service skynet-agent-local.service
skynet doctor --report
skynetd authorize-start
skynet do "open firefox on workspace 2"
skynet stop
```

For visual operation, install the pinned runtime described in [models.md](models.md) under `~/.local/bin/llama-server`. Review the download using `skynet-setup-models --dry-run`, then run `skynet-setup-models --yes` to fetch, verify and start the model. Keep `~/.local/share/skynet/models` as a real directory (not a symlink), because `skynet-model-check` rejects symlinked model directories. Setup checks the local Unix socket for readiness. The example YAML describes the defaults. The executable reads the model lock and the environment defined in the user units.

To remove the core, stop its user units with `systemctl --user stop skynet-agent-local skynetd llama-server`, then remove the installed packages with pacman. User model files, configuration, screenshots and audit state live outside the package.
