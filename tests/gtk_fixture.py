import gi, json, os, sys, time
from pathlib import Path

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib

name = sys.argv[1] if len(sys.argv) > 1 else "ncu-fixture"
GLib.set_prgname(name)
GLib.set_application_name(name)
window = Gtk.Window(title=name)
window.set_default_size(850, 600)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.add(box)
button = Gtk.Button(label="Increment")
box.pack_start(button, False, False, 0)
entry = Gtk.Entry()
entry.set_text("initial")
box.pack_start(entry, False, False, 0)
scroll = Gtk.ScrolledWindow()
box.pack_start(scroll, True, True, 0)
text = Gtk.TextView()
text.get_buffer().set_text("Type here\n" + "Scroll line\n" * 200)
scroll.add(text)
path = Path(os.environ["XDG_RUNTIME_DIR"]) / f"{name}.json"
state = dict(events=[], clicks=0, entry="initial", text="", selection=[])


def save():
    state["text"] = text.get_buffer().get_text(
        text.get_buffer().get_start_iter(), text.get_buffer().get_end_iter(), True
    )
    bounds = entry.get_selection_bounds()
    state["selection"] = list(bounds)
    state["entry"] = entry.get_text()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)
    return True


def event(widget, e):
    if e.type in (
        Gdk.EventType.KEY_PRESS,
        Gdk.EventType.KEY_RELEASE,
        Gdk.EventType.BUTTON_PRESS,
        Gdk.EventType.BUTTON_RELEASE,
    ):
        state["events"].append(
            dict(
                type=str(e.type),
                key=(
                    e.get_keyval()[1]
                    if e.type in (Gdk.EventType.KEY_PRESS, Gdk.EventType.KEY_RELEASE)
                    else 0
                ),
                button=(
                    e.get_button()[1]
                    if e.type
                    in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE)
                    else 0
                ),
                modifiers=str(e.get_state()),
                time=time.monotonic(),
            )
        )
        save()
    return False


for widget in (window, button, entry, text):
    widget.connect("event", event)


def clicked(b):
    state["clicks"] += 1
    save()


button.connect("clicked", clicked)
entry.connect("changed", lambda e: save())
text.get_buffer().connect("changed", lambda b: save())
window.connect("destroy", Gtk.main_quit)
window.show_all()
window.maximize()
entry.grab_focus()
GLib.timeout_add(50, save)
Gtk.main()
