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
