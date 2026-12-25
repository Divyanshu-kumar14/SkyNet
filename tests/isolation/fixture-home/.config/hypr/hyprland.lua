hl.config({
  misc = {
    disable_autoreload = true,
    -- The harness starts Hyprland directly and owns its lifecycle.
    disable_watchdog_warning = true,
    disable_hyprland_logo = true,
    disable_splash_rendering = true,
    force_default_wallpaper = 0,
    name_vk_after_proc = true,
  },
  input = {
    virtualkeyboard = {
      release_pressed_on_close = true,
    },
  },
  ecosystem = { enforce_permissions = false },
  animations = { enabled = false },
  decoration = {
    rounding = 0,
    blur = { enabled = false },
    shadow = { enabled = false },
  },
})
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = "auto" })
hl.monitor({
  output = "HEADLESS-1",
  mode = "1920x1080@60",
  position = "0x0",
  scale = "1.25",
  transform = 0,
})
hl.monitor({
  output = "HEADLESS-2",
  mode = "1600x900@60",
  position = "-720x0",
  scale = "1.25",
  transform = 1,
})
-- SkyNet's virtual keyboard must not trigger compositor keybinds/global
-- shortcuts (stop or confirmation chords); it still delivers text to apps.
hl.device({
  name = "hl-virtual-keyboard-skynet-input",
  keybinds = false,
  release_pressed_on_close = true,
})
hl.device({
  name = "hl-virtual-keyboard-skynetd",
  keybinds = false,
  release_pressed_on_close = true,
})
-- The independent test driver must exercise the compositor binding.
hl.device({
  name = "hl-virtual-keyboard-wtype",
  keybinds = true,
  resolve_binds_by_sym = true,
})
hl.bind("SUPER + SHIFT + SPACE", hl.dsp.global("skynet:stop"))
