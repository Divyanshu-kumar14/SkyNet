"""Interactive GTK4 fixtures for the disposable evaluation session."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from tasks.setup.common import (  # noqa: E402
    fixture_environment,
    load_state,
    safe_relative_path,
    write_json_file,
)


def main() -> int:
    from skynet_agent.eval.runner import _preflight

    _preflight()
    home, directory = fixture_environment()
    state = load_state(directory)
    scenario = state["scenario"]
    source = sys.argv[1:] == ["--source"]
    app = Gtk.Application(application_id="dev.skynet.source" if source else "dev.skynet.fixture")

    def save(**values):
        state.update(values)
        write_json_file(directory / "state.json", state)

    def activate(application):
        title = "Verification" if source else state.get("window_title", scenario.title())
        window = Gtk.ApplicationWindow(application=application, title=title)
        window.set_default_size(480, 420)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        box.set_size_request(340, -1)
        window.set_child(box)

        def button(label, action):
            widget = Gtk.Button(label=label)
            widget.connect("clicked", lambda _: action())
            box.append(widget)
            return widget

        def field(label, action):
            entry = Gtk.Entry(placeholder_text=label)
            caption = Gtk.Label(label=label, xalign=0)
            caption.set_mnemonic_widget(entry)
            box.append(caption)
            box.append(entry)
            entry.connect("changed", lambda widget: action(widget.get_text()))
            return entry

        if scenario == "form":

            def edit(name, value):
                state["fields"][name] = value
                save()

            for name in state["field_order"]:
                field(name, lambda value, key=name: edit(key, value))
            button("Submit", lambda: save(submitted=True))
        elif scenario == "workflow":
            from tasks.setup.workflow import transition

            def apply(action, value="", *, redraw=True):
                if transition(state, action, value):
                    save()
                    if redraw:
                        render_workflow()

            def render_workflow():
                while (child := box.get_first_child()) is not None:
                    box.remove(child)
                index = state["stage"]
                stages = state["stages"]
                box.append(Gtk.Label(label=f"Page {index + 1} of {len(stages) + 1}"))
                if index < len(stages):
                    current = stages[index]
                    name = current["field"]
                    options = current.get("options")
                    if options:
                        box.append(Gtk.Label(label=name))
                        for option in options:
                            button(option, lambda choice=option: apply("choice", choice))
                        box.append(
                            Gtk.Label(label=f"Selected: {state['values'].get(name, 'none')}")
                        )
                    else:
                        entry = field(name, lambda value: apply("edit", value, redraw=False))
                        entry.set_text(state["values"].get(name, ""))
                    button("Next", lambda: apply("next"))
                else:
                    box.append(Gtk.Label(label="Review draft"))
                    for stage in stages:
                        name = stage["field"]
                        box.append(Gtk.Label(label=f"{name}: {state['values'].get(name, '')}"))
                    if state["saved"]:
                        box.append(Gtk.Label(label="Draft saved"))
                    else:
                        button("Save draft", lambda: apply("save"))
                    button("Submit", lambda: apply("submit"))
                if index > 0:
                    button("Back", lambda: apply("back"))

            render_workflow()
        elif scenario == "settings":

            def toggle(widget):
                state["settings"]["local_diagnostics"] = widget.get_active()
                save(changed_settings=["local_diagnostics"])

            def privacy():
                switch.set_visible(True)
                save(panel="privacy", visited_panels=["general", "privacy"])

            button("Privacy", privacy)
            switch = Gtk.CheckButton(label="Local diagnostics", visible=False)
            switch.connect("toggled", toggle)
            box.append(switch)
        elif scenario == "search":

            def search():
                for widget in results:
                    box.remove(widget)
                results.clear()
                query = entry.get_text()
                save(query=query, result_index=None, opened_url="", opened_title="")
                for item in state["results"]:
                    if query and query.casefold() in item["title"].casefold():
                        results.append(button(item["title"], lambda row=item: open_item(row)))

            def open_item(row):
                save(result_index=row["index"], opened_url=row["url"], opened_title=row["title"])
                window.set_title(row["title"])

            results = []
            entry = field("Search", lambda query: save(query=query))
            entry.connect("activate", lambda _: search())
            button("Search", search)
        elif scenario in {"filemanager", "filemanager-trash"}:
            item = state["files"][0]
            folder = safe_relative_path(home, state["directory"], "directory")
            original = safe_relative_path(folder, item["name"], "source")
            box.append(Gtk.Label(label=f"Documents / {original.name}"))

            def rename():
                name = entry.get_text()
                if not name or Path(name).name != name or name in {".", ".."}:
                    return
                destination = safe_relative_path(folder, name, "rename")
                if destination.exists():
                    return
                original.rename(destination)
                item["name"] = name
                save(last_rename={"from": original.name, "to": name})

            def trash():
                target = safe_relative_path(home, ".local/share/Trash/files", "trash")
                target.mkdir(parents=True, mode=0o700, exist_ok=True)
                destination = target / original.name
                if destination.exists() or destination.is_symlink():
                    return
                original.rename(destination)
                save(
                    files=[],
                    trash=[
                        {
                            "original_path": str(original.relative_to(home)),
                            "trash_path": str(destination.relative_to(home)),
                            "mode": "trash",
                        }
                    ],
                )

            if scenario == "filemanager":
                entry = field("New name", lambda _: None)
                entry.connect("activate", lambda _: rename())
                button("Rename", rename)
            else:
                button("Move to Trash", trash)
        elif scenario == "dialog":

            def confirm():
                dialog.close()
                state["dialog"].update(visible=False, blocking=False, confirmed=True)
                state["target"]["completed"] = True
                save(underlying_action="save", underlying_saved=True)

            box.append(Gtk.Label(label="Save pending"))
            dialog = Gtk.ApplicationWindow(
                application=application,
                title="Unsaved changes",
                transient_for=window,
                modal=True,
            )
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
            content.append(Gtk.Label(label=state["dialog"]["message"]))
            accept = Gtk.Button(label="Save")
            accept.connect("clicked", lambda _: confirm())
            content.append(accept)
            dialog.set_child(content)
            window.present()
            dialog.present()
        elif scenario == "ocr-transfer":
            if source:
                box.append(Gtk.Label(label="Verification code"))
                # Render digits only into the synthetic source window, with no accessible text.
                canvas = Gtk.DrawingArea(content_width=320, content_height=100)

                def draw(_, context, width, height):
                    context.set_source_rgb(1, 1, 1)
                    context.paint()
                    context.set_source_rgb(0, 0, 0)
                    context.set_font_size(58)
                    context.move_to(80, 70)
                    context.show_text(state["source_screen"]["value"])

                canvas.set_draw_func(draw)
                box.append(canvas)
            else:

                def enter(value):
                    state["target_app"]["value"] = value
                    save(copied_value=value, read_method="ocr")

                field("Code", enter)
        elif scenario == "multi-monitor":

            def clicked():
                monitors = json.loads(subprocess.check_output(["hyprctl", "-j", "monitors"]))
                focused = next(m["name"] for m in monitors if m["focused"])
                save(
                    monitors=monitors,
                    active_monitor=focused,
                    active_window="secondary",
                    clicked=True,
                    click_monitor=focused,
                    click_target="Continue",
                )

            output = "HEADLESS-1" if source else "HEADLESS-2"
            monitors = Gdk.Display.get_default().get_monitors()
            monitor = next(m for m in monitors if m.get_connector() == output)
            if source:
                box.append(Gtk.Label(label="Primary display"))
            else:
                button("Continue", clicked)
            window.fullscreen_on_monitor(monitor)
        else:
            raise ValueError(f"unsupported scenario {scenario}")
        if scenario != "dialog":
            window.present()
        (directory / ("source.ready" if source else "gui.ready")).touch()

    app.connect("activate", activate)
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
