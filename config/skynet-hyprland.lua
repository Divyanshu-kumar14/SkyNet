-- Load with dofile from hyprland.lua to opt in to global activation.
-- Uses SUPER + ALT + A to avoid conflicting with Omarchy's SUPER + SPACE menu
-- and SUPER + SHIFT + A / SUPER + CTRL + SHIFT + A bindings.
hl.bind("SUPER + ALT + A", hl.dsp.exec_cmd("skynet-overlay --assistant"), {
  description = "Open the SkyNet assistant",
})
