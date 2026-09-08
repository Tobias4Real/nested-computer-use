"""Text-input test targets; setup plus read-only buffer telemetry."""

import hashlib, json, os, sys, time
from pathlib import Path

path = Path(os.environ["XDG_RUNTIME_DIR"]) / "text-fixture.json"


def save(value, **extra):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            dict(
                length=len(value),
                sha256=hashlib.sha256(value.encode()).hexdigest(),
                **extra
            )
        )
    )
    tmp.replace(path)


if "--blender" in sys.argv:
    import bpy

    bpy.context.preferences.view.show_splash = False
    text = bpy.data.texts.new("Text input validation")
    area = next(a for a in bpy.context.screen.areas if a.type == "VIEW_3D")
    area.type = "TEXT_EDITOR"
    area.spaces.active.text = text

    def sample():
        save(
            text.as_string(),
            x=area.x + area.width // 2,
            y=bpy.context.window.height - area.y - area.height // 2,
        )
        return 0.05

    bpy.app.timers.register(sample, first_interval=0.1, persistent=True)
else:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib

    GLib.set_prgname("text-fixture")
    window = Gtk.Window(title="text-fixture")
    window.set_default_size(800, 600)
    scroll = Gtk.ScrolledWindow()
    window.add(scroll)
    text = Gtk.TextView()
    scroll.add(text)
    buffer = text.get_buffer()
    if "--slow" in sys.argv:

        def slow_key(widget, event):
            time.sleep(0.005)
            return False

        text.connect("key-press-event", slow_key)

    def sample():
        save(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))
        return True

    window.show_all()
    text.grab_focus()
    GLib.timeout_add(50, sample)
    Gtk.main()
