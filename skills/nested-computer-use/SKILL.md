---
name: nested-computer-use
description: Control applications inside an isolated labwc Wayland session using the nested_computer_use MCP bridge, including Blender screenshots, typing and modifier drags. Use for this bridge, not host desktop automation.
---

With the default manifest-free MCP registration, create a headless desktop using
`create_session(name, request_id, owner?, task?, width?, height?)`. Keep the same
request ID when retrying creation. Record the returned stable `session_id` and
pass it to every observation and input tool; there is no current session.
Use `list_sessions` / `get_session` to inspect lifecycle and ownership. A stopped
or failed session stays that way; never silently substitute a new desktop.
`launch_app(session_id, argv?, profile?)` uses the private environment. A successful
process launch does not establish window/application readiness; observe next.
Named launch profiles can isolate application-specific profile/socket directories.

Creation and launch never open a viewer. Use `request_help(session_id, message)`
to set Needs attention; only the user opens `ncu manager` and chooses what to
watch. Selecting a session is observational; explicit Take control / Return to
agent changes ownership. Closing the manager leaves sessions running.
`stop_session` terminates session applications; `cleanup_session` explicitly
removes terminated runtime artifacts. Leave desktops available for inspection
unless the task calls for stopping them.

With `ncu mcp --session PATH`, tools retain their original fixed-session schemas
without `session_id`. Every app/window belongs to that manifest. Never substitute
the host display, uinput, X11 tools, portals, or another Computer Use server if
this bridge fails.

Use `list_apps` to identify the app. Prefer the returned session-qualified
`window_id` if multiple windows share an app ID. `get_app_state` returns an output
screenshot, not a cropped app image: coordinates include compositor decorations.
Observe before coordinate actions, and again after resizing or ownership changes.
Only one output with normal transform is supported; the reported dimensions and
scale are authoritative. Each successful action also returns a fresh screenshot.
The `stable` observation flag is a sampling heuristic, not proof of task completion.

For Blender, use `drag` with `mouse_button: "middle"` to orbit, add
`modifiers: ["shift"]` to pan, or `["ctrl"]` to zoom. `press_key` accepts chords
such as `ctrl+a` and XKB names such as `Return`, `F2`, and `KP_0`. `type_text`
types Unicode literally on its fast batch path. `press_key` holds keys and
modifiers for integer `duration_ms` (1–10,000, default 150 ms).

Observations include compositor `pointer` state (`locked`, screenshot-pixel
`x`/`y`, and `epoch`). After takeover or resize, observe again. Use
`mouse_move` with screenshot-pixel `dx`/`dy` to move without a held button,
including while locked. Absolute click, scroll and drag positioning is rejected
while locked. Confinement alone permits absolute positioning. The tested Blender 5.2 build exposes no AT-SPI tree;
use screenshots. For supported GTK applications, use only element references
from the latest observation; an action invalidates the previous references.

Manual takeover rejects agent actions and releases held input. Do not resume
agent ownership on your own after a person takes over. F12 in the native nested
window toggles ownership; local preview buttons and `ncu mode` provide explicit
controls. The headless preview streams GPU/shared-memory buffers. Take control
grants the user manual mouse/keyboard access and rejects agent input; focus loss
releases manual input. Return to agent explicitly resumes agent access.

If a legacy native nested session stops delivering frames while hidden, report
the capture failure. New agent desktops already use headless rendering. Switching backends
requires a new session; do not redirect an existing manifest. On a bridge or
compositor failure, report the error and restart an isolated session when the
task authorizes it. Launch apps with `ncu launch --session ... -- COMMAND` to
keep their Wayland socket, D-Bus and accessibility bus inside the session.
