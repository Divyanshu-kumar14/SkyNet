-- Load with dofile from hyprland.lua to opt in to global activation.
hl.bind("SUPER + SPACE", hl.dsp.exec_cmd("skynet-overlay --assistant"), {
  description = "Open the SkyNet assistant",
})
