# Nested Computer Use

A direct Wayland Computer Use MCP bridge for an isolated labwc session. The first
milestone works: GPU-accelerated Blender, screenshots, clicks, Unicode typing,
keys, middle-button orbit, Shift+middle pan and Ctrl+middle zoom. No Xwayland,
portal remote desktop, VNC, uinput, XTest or host automation backend is used.

## Build

The tested platform is Fedora 44, with labwc **0.9.6** at commit
`12987307a5de32db5acbb3f59d41277373ab969e`, linked to **wlroots 0.19.3**.
`versions.json` records source pins and protocol hashes. The build refuses a
different wlroots version or an incompatible labwc checkout.

```bash
cd /code/misc/nested-computer-use
./scripts/install-deps-fedora.sh
./scripts/build.sh
```

The compositor builds into `build/labwc/labwc`; the persistent client is
`build/ncu-wayland`. No system compositor is replaced. The patch is
[`patches/labwc-0.9.6-ncu.patch`](patches/labwc-0.9.6-ncu.patch).
For another distribution, install equivalent development packages from the
Fedora script and the exact wlroots version before building. Python uses the
system interpreter so PyGObject and pyatspi are available without pip.

## Start and use

Keep the native nested Wayland window when the host supplies frames reliably:

```bash
session=$(./ncu start)
./ncu launch --session "$session" -- blender --factory-startup
./ncu status --session "$session"
```

The launcher resolves the host socket to an absolute path **before** replacing
`XDG_RUNTIME_DIR`. It creates a separate mode-0700 runtime, compositor socket,
D-Bus session, accessibility bus, configuration directory and process identities.
Every application must be started with `ncu launch`. The manifest contains the
actual socket names, not guessed `wayland-0` paths. `DISPLAY` and inherited
`WAYLAND_SOCKET` are removed from application environments. Applications still
share your filesystem and UID; this is desktop input isolation, not an OS sandbox.

For background operation on a host that throttles hidden windows:

```bash
session=$(./ncu start --backend headless --preview --width 1280 --height 800)
./ncu launch --session "$session" -- blender --factory-startup
```

This explicitly creates a new headless render session and a local GTK view-only
preview. Closing, covering or minimizing that preview does not stop rendering.
The preview has no input-forwarding code. Its pause button selects manual mode,
but manual mouse/keyboard interaction is available only through the native
nested backend. There is no automatic backend/session switch after a failure.

Both backends request GLES2 on `/dev/dri/renderD128`. Set `NCU_RENDER_NODE` before
starting if your GPU uses another node. Inspect `labwc.log` for the actual GL
renderer; startup errors are written there and to `build/launcher.log`.

```bash
./ncu call --session "$session" list_apps
./ncu call --session "$session" get_app_state --args '{"app":"blender"}' --image /tmp/blender.png
./ncu call --session "$session" drag \
  --args '{"app":"blender","from_x":500,"from_y":350,"to_x":650,"to_y":410,"mouse_button":"middle","modifiers":["shift"]}' \
  --image /tmp/blender-after.png
./ncu mode --session "$session" manual
./ncu mode --session "$session" agent
./ncu resize --session "$session" 1280 800 --scale 1
./ncu stop --session "$session"
```

`ncu stop` stops only the authenticated session's recorded processes. Runtime
logs and the manifest remain for diagnosis; stopped manifests never connect to
the host or start replacement sessions.

## Codex configuration

Generate a configuration for the exact running session:

```bash
./scripts/codex-config.py "$session" > config/codex.local.toml
```

Add its `[mcp_servers.nested_computer_use]` table to your Codex configuration, or
register it with `codex mcp add nested_computer_use -- /absolute/path/ncu mcp
--session /absolute/path/session.json`. The generated snippet sets the stdio
command, arguments and timeouts; it does not edit your user configuration.
This follows the [official MCP configuration documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
The server exposes `list_apps`, `get_app_state`, `click`, `type_text`, `press_key`,
`drag`, `scroll`, `set_value` and `select_text`. The short usage skill is in
[`skills/nested-computer-use/SKILL.md`](skills/nested-computer-use/SKILL.md).

## Coordinates, observations and ownership

- Screenshots are PNG MCP image blocks plus text and `structuredContent`
  metadata. They cover the **whole output**, including decorations and any
  overlapping windows. Coordinates are screenshot pixels with a top-left origin.
  Individual window geometry is reported as unavailable: the chosen toplevel
  protocol does not provide it. There is no fabricated accessibility tree.
- Window IDs combine session identity and a monotonically allocated handle ID.
  Ambiguous app names require the returned `window_id`. Closing/reopening a
  window never reuses its handle. Recent app history and launching arbitrary
  host apps through `get_app_state` are not implemented.
- Only one output, a normal transform and integer scale 1–3 are supported.
  Resize or takeover invalidates prior coordinate/element observations. Relative
  drag motion accounts for scale and supports Blender pointer locks.
- Actions serialize across MCP clients. Their enqueue epoch is retained through
  queues. Compositor-side arming is revoked on every ownership transition.
  Physical F12 in the native window toggles ownership and is consumed. The title
  shows the session and current mode. Agent mode filters host keyboard, pointer
  and gestures; touch/tablet devices are not attached in this opt-in mode.
- The control, capture and virtual input globals are restricted to a single
  Wayland client created from an inherited socketpair FD. Ordinary applications
  on the public session socket cannot bind them. The local Unix control service
  is UID-restricted and is intended for trusted local clients. It is not a
  security boundary against malicious programs already running as your UID.
- Takeover cancels compositor interactions and pointer constraints, ends grabs,
  releases held keys/buttons and clears modifiers and repeat state. It cannot
  undo events an application already received. Disconnect of the persistent
  client forces manual mode. MCP cancellation, EOF or disconnect during an
  action also revokes ownership. Reconnection to the Wayland client requires a
  new session; there is no silent reacquisition.
- `wl_display.sync` is used for protocol ordering only. After actions, the
  bridge captures fresh frames separated in time until pixels stabilize or a
  bounded observation period expires. `observation.stable` is a heuristic;
  animations, delayed UI work and application-specific completion still need
  task-specific verification. A capture timeout returns an error, not an old
  screenshot.

## Accessibility and compatibility baseline

AT-SPI runs in a separate worker on the private session bus. The bridge supports
exposed Action clicks, EditableText/Value setting, Text selection, and Component
`scrollTo` edges. Unsupported interfaces return errors. References are scoped
to a window and observation and are invalidated by subsequent snapshots;
ownership changes require a new observation. Semantic operations check ownership
before and after dispatch. An already dispatched D-Bus action, like an already
delivered input event, cannot be rolled back by takeover.

The tested GTK 3 fixture exposes all these interfaces. Blender **5.2.0** on this
machine registers no AT-SPI application; its viewport and controls are therefore
operated visually. Blender reports OpenGL 4.6 with the AMD Radeon RX 9070 XT.
The distro Blender package logs an OpenColorIO 2.5/config versus 2.4.2/library
mismatch and uses fallback color management; viewport/input tests still pass.

The public reference is pinned in `versions.json`, with its exact tool definition
source and license in `baseline/`. It is a provisional interface reference.
**The installed Codex Computer Use binary/tools are unavailable in this
environment**, so their actual schemas and results could not be captured.
`baseline/installed-codex.json` records that gap. To capture them where installed:

```bash
./scripts/capture_mcp.py --out baseline/installed --app Blender -- /path/to/actual/mcp-server ARGS
```

This captures `initialize`, `tools/list`, `list_apps` and optional `get_app_state`
responses. It performs no click/input operations. Our captured wire results are
kept separately from the unavailable installed baseline. Platform-specific
`click_method` values return explicit unsupported errors; `auto` and
`accessibility` are understood. Drag button/modifier options, coordinate scrolling
and `select_text` are documented extensions.

## Validation

```bash
# Fresh, isolated sessions; no test injects input into the real host.
./scripts/validate.sh
```

The Blender fixture writes read-only telemetry to prove that MCP orbit, pan,
zoom, text and scrolling changed Blender state. It is a test aid, not a control
backend. The ownership tests put a native nested compositor inside a separate
headless test host, allowing genuine backend-forwarded input without touching
the real host desktop. They check F12, manual/agent exclusivity, a host sentinel,
privileged global filtering, obscured/minimized rendering and bridge death.
Further tests cover two MCP clients, takeover during a modifier drag, stale
coordinates, scale 2, AT-SPI reference invalidation, compositor failure and MCP
client death/EOF/cancellation. Results and screenshots are in `build/validation/`;
see [`VALIDATION.md`](VALIDATION.md) for the recorded run and remaining limits.

New bridge code is MIT licensed; the labwc patch is GPL-2.0-only. Protocol XML
files retain their upstream licenses. The public adapter reference retains its
own MIT license.
