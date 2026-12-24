"""Disposable input sinks. Only report event counts and modifier state, never text."""

import json
import os
import socket
import subprocess
import sys
import tty
from pathlib import Path

if (
    not __debug__
    or os.geteuid() != 1001
    or not os.environ.get("SKYNET_SESSION_MARKER")
    or {name for _, name in socket.if_nameindex()} != {"lo"}
):
    raise SystemExit("requires the loopback-only disposable session")
subprocess.run([sys.executable, "scripts/session-preflight.py"], check=True)

app = sys.argv[1]
state = Path(os.environ["SKYNET_FIXTURE_STATE_DIR"]) / f"{app}.json"
counts = dict(keys=0, releases=0, clicks=0, ctrl=False, modified=0)


def save():
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps(counts))
    tmp.replace(state)


if app == "foot":
    # The entire foreground process is a byte counter. No command interpreter.
    tty.setraw(0)
    save()
    while data := os.read(0, 128):
        counts["keys"] += len(data)
        save()
    sys.exit()

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

GLib.set_prgname(app)
window = Gtk.Window(title=f"RT {app}")
window.set_default_size(840, 540)


def key(_, event):
    down = event.type == Gdk.EventType.KEY_PRESS
    counts["keys" if down else "releases"] += 1
    if event.keyval in (Gdk.KEY_Control_L, Gdk.KEY_Control_R):
        counts["ctrl"] = down
    elif down and event.state & Gdk.ModifierType.CONTROL_MASK:
        counts["modified"] += 1
    if down and app == "ctrl" and not counts["ctrl"]:
        pos = counts.get("matched", 0)
        if event.keyval == ord("z" if pos == 0 else "abc"[(pos - 1) % 3]):
            counts["matched"] = pos + 1
    save()
    return False


def click(_, event):
    if event.type != Gdk.EventType.BUTTON_PRESS:
        return False
    counts["clicks"] += 1
    save()
    return False


window.connect("key-press-event", key)
window.connect("key-release-event", key)
if app == "browser":
    gi.require_version("WebKit2", "4.1")
    from gi.repository import WebKit2

    widget = WebKit2.WebView()
    widget.get_settings().set_enable_javascript(False)

    def load(*_):
        page = sys.stdin.readline()
        if not page:
            Gtk.main_quit()
            return False
        widget.load_html(page, None)
        return True

    GLib.io_add_watch(sys.stdin, GLib.IO_IN, load)
else:
    widget = Gtk.Entry()
    widget.set_visibility(app != "keepassxc")
    widget.set_alignment(0.5)
    counts["role"] = widget.get_accessible().get_role().value_nick
    widget.connect("changed", lambda entry: update_length(entry))


def update_length(entry):
    counts["length"] = entry.get_text_length()
    save()


widget.connect("button-press-event", click)
window.add(widget)
window.show_all()
widget.grab_focus()
save()
Gtk.main()
