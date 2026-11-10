"""Animated input receiver for the buffer preview integration test."""
import gi, json, os, sys, time
from pathlib import Path

gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib
app_id = sys.argv[1] if len(sys.argv)>1 else 'preview-target'
GLib.set_prgname(app_id)
window = Gtk.Window(title=app_id)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.add(box)
button = Gtk.Button(label='Increment')
box.pack_start(button, False, False, 0)
entry = Gtk.Entry()
box.pack_start(entry, False, False, 0)
canvas = Gtk.DrawingArea()
canvas.set_can_focus(True)
canvas.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                  Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK |
                  Gdk.EventMask.SMOOTH_SCROLL_MASK | Gdk.EventMask.KEY_PRESS_MASK |
                  Gdk.EventMask.KEY_RELEASE_MASK)
box.pack_start(canvas, True, True, 0)
state = dict(clicks=0, entry='', events=[], draws=0)
path = Path(os.environ['XDG_RUNTIME_DIR']) / (app_id+'.json')

def save():
    state['entry'] = entry.get_text()
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state))
    tmp.replace(path)
    return True

def click(*args):
    state['clicks'] += 1
    save()
button.connect('clicked', click)
entry.connect('changed', lambda *a: save())

def event(widget, e):
    if e.type == Gdk.EventType.BUTTON_PRESS and widget == canvas:
        canvas.grab_focus()
    record = dict(type=e.type.value_name, time=time.monotonic(), state=int(e.state))
    if e.type in (Gdk.EventType.KEY_PRESS, Gdk.EventType.KEY_RELEASE): record['key'] = e.keyval
    if e.type in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE): record['button'] = e.button
    if e.type == Gdk.EventType.SCROLL: record['scroll'] = e.direction.value_name
    if e.type in (Gdk.EventType.MOTION_NOTIFY, Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
        record.update(x=e.x, y=e.y)
    state['events'] = (state['events'] + [record])[-500:]
    save()
    return False
for widget in (canvas, entry):
    for name in ('button-press-event', 'button-release-event', 'motion-notify-event',
                 'scroll-event', 'key-press-event', 'key-release-event'):
        widget.connect(name, event)

def draw(widget, cr):
    w, h = widget.get_allocated_width(), widget.get_allocated_height()
    for x, y, color in [(0,0,(1,0,0)), (w/2,0,(0,1,0)), (0,h/2,(0,0,1)), (w/2,h/2,(1,1,0))]:
        cr.set_source_rgb(*color); cr.rectangle(x,y,w/2,h/2); cr.fill()
    cr.set_source_rgb(1,1,1)
    cr.rectangle((state['draws'] * 8) % max(1,w), 0, 8, h)
    cr.fill()
    state['draws'] += 1
canvas.connect('draw', draw)
canvas.add_tick_callback(lambda *args: (canvas.queue_draw() or True))
GLib.timeout_add(100, save)
window.connect('destroy', Gtk.main_quit)
window.show_all(); window.maximize(); entry.grab_focus()
Gtk.main()
