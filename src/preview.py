"""Host-side view-only GTK preview. No keyboard, pointer or clipboard forwarding."""

import base64, sys, threading, time
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GdkPixbuf, GLib
from ncu import request, read_session

session = sys.argv[1]
manifest = read_session(session)
window = Gtk.Window(title=f'Nested Computer Use — {manifest["id"]} — view only')
window.set_default_size(1100, 740)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.add(box)
bar = Gtk.Box(spacing=10)
box.pack_start(bar, False, False, 4)
label = Gtk.Label(label="Connecting…")
bar.pack_start(label, True, True, 4)
for text, mode in [("Take over / pause agent", "manual"), ("Return to agent", "agent")]:
    button = Gtk.Button(label=text)
    button.connect(
        "clicked",
        lambda b, m: threading.Thread(
            target=lambda: request(session, dict(op="mode", mode=m)), daemon=True
        ).start(),
        mode,
    )
    bar.pack_end(button, False, False, 4)
view = Gtk.Image()
box.pack_start(view, True, True, 0)
closed = False


def close(*args):
    global closed
    closed = True
    Gtk.main_quit()


window.connect("destroy", close)


def update(result):
    if closed:
        return False
    if "image" not in result:
        label.set_text(
            result.get("content", [{"text": "Preview unavailable"}])[0]["text"]
        )
        return False
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(base64.b64decode(result["image"]))
    loader.close()
    pix = loader.get_pixbuf()
    width = max(1, view.get_allocated_width())
    height = max(1, view.get_allocated_height())
    ratio = min(width / pix.get_width(), height / pix.get_height(), 1)
    view.set_from_pixbuf(
        pix.scale_simple(
            max(1, int(pix.get_width() * ratio)),
            max(1, int(pix.get_height() * ratio)),
            GdkPixbuf.InterpType.BILINEAR,
        )
    )
    label.set_text(
        f'{result["mode"].upper()} · {result["width"]} × {result["height"]} · view only'
    )
    return False


def frames():
    while not closed:
        try:
            GLib.idle_add(update, request(session, dict(op="preview")))
        except Exception:
            GLib.idle_add(close)
            return
        time.sleep(0.15)


threading.Thread(target=frames, daemon=True).start()
window.show_all()
if "--minimized" in sys.argv[2:]:
    GLib.timeout_add(250, lambda: window.iconify())
Gtk.main()
