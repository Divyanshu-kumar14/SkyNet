hl.config({
  misc = {
    disable_autoreload = true,
    disable_hyprland_logo = true,
    disable_splash_rendering = true,
    force_default_wallpaper = 0,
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
