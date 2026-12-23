# Nested Computer Use guide

[Quick start](../README.md) · [Build](#build) · [Manager](#background-sessions-and-the-manager) · [Web viewer](#read-only-web-manager) · [Profiles](#application-launch-profiles) · [Standalone sessions](#standalone-sessions-and-previews) · [Input](#coordinates-observations-and-ownership) · [Validation](#validation)

Run the commands below from the repository root. Read the
[security model](../SECURITY.md) before connecting an agent.

## Build

Development and validation have used Fedora 44 and 45, with labwc **0.9.6** at commit
`12987307a5de32db5acbb3f59d41277373ab969e`. The build compiles **wlroots 0.19.3**
and **libsfdo 0.1.4** from pinned source commits and links them statically into
labwc, even when system shared libraries are installed. `versions.json` records
source pins and protocol hashes. The build refuses incompatible source checkouts.

```bash
./scripts/install-deps-fedora.sh
./scripts/build.sh
```

Use `./scripts/install-deps-fedora.sh --build-only` for a build and unit test
environment without Blender and the other runtime packages.

The build installs labwc in `build/labwc/labwc` and the Wayland helper in
`build/ncu-wayland`. Your system compositor stays in place. Start fresh
sessions after rebuilding the compositor.

| Patch | Purpose |
| --- | --- |
| [labwc control](../patches/labwc-0.9.6-ncu.patch) | Checks input ownership and restricts privileged Wayland interfaces. |
| [labwc dependency pins](../patches/labwc-0.9.6-bundled-deps.patch) | Selects the bundled wlroots and libsfdo revisions and disables Xwayland. |
| [wlroots headless timing](../patches/wlroots-0.19.3-headless-timing.patch) | Uses a monotonic clock so rounding the 60 Hz refresh interval to milliseconds does not accumulate drift. |
| [wlroots input switches](../patches/wlroots-0.19.3-libinput-switch.patch) | Handles unknown switch types when building with libinput 1.33 or later. |

For another distribution, install equivalent development packages from the
Fedora script before building. Python uses the
system interpreter so PyGObject and pyatspi are available without pip.

The client build produces `build/ncu-preview`, the Rust/libadwaita manager and
standalone viewer. GTK >= 4.14, libadwaita >= 1.4 and Rust >= 1.85 are required.
Cargo uses the committed lockfile. With rustup, the repository pins Rust
1.85.0. Fedora's packaged Cargo uses the distribution toolchain. The direct crates are
GTK, libadwaita, serde_json and libc. GLib/GIO come through GTK's re-exports.
The client links the system Vulkan loader. Building requires Vulkan headers
with `VK_KHR_video_encode_av1` and `VK_KHR_video_encode_h264`. The bundled
compute shaders are precompiled, so normal builds need no shader compiler.
Only the optional VA-API and CPU web backends use FFmpeg at runtime.

```bash
./ncu manager
./ncu preview --session /absolute/path/session.json
./scripts/validate.sh
```

Rust is the default and sole viewer. `NCU_VIEWER=rust` remains accepted;
`NCU_VIEWER=c` and unknown values fail explicitly. There is no runtime fallback.
Closing the UI leaves sessions and applications running.

The Rust shell owns the manager model, asynchronous CLI RPCs, adaptive sidebar,
status pages and toasts. Its GtkBuilder layout is embedded from
`rust/ncu-viewer/resources/`. The Rust viewer owns Wayland connection/setup,
DMA-BUF/SHM capture, native buffer retirement and manual input, including host
pointer locking. GDK owns the host display; the viewer never dispatches or
disconnects it. Generated C protocol metadata remains, but the old C viewer,
manager and transitional core interface have been removed. Python orchestration
and the separate C agent helper remain. See [implementation boundaries and
validation](rust-libadwaita-status.md).

Compilation can run entirely inside a Fedora Toolbox container with this checkout
mounted there. Run the dependency installer and build script inside the container;
wlroots and libsfdo development packages and host overlays are unnecessary.
The resulting executables still use other system shared libraries, which must be
available on the host when running there. Check with `ldd build/labwc/labwc`;
it should contain no `libwlroots` or `libsfdo` dependency. Existing build directories
are reconfigured automatically to discard cached system dependencies.

## Background sessions and the manager

Register NCU once, without a manifest. Either copy the generated table into
your Codex configuration or use the CLI registration command.

```bash
./scripts/codex-config.py > config/codex.local.toml
# Alternatively, register the server directly with Codex.
codex mcp add nested_computer_use -- "$PWD/ncu" mcp
```

The persistent local broker maintains a registry while independent supervisors
own each desktop. MCP clients can disconnect and reconnect without stopping
applications. There is no current session: every observation and input call takes
an explicit `session_id`, and actions serialize per session across clients.
Separate sessions can progress concurrently, including on one MCP connection.
Receipt checks and cancellation RPCs run outside the stdin reader, so a stalled
session cannot block another session's cancellation or EOF input cleanup.
The adapter releases a session's workers once all of its requests and
revocations finish. The next request for that session starts fresh workers.

Use these MCP tools:

- `create_session({name, request_id, width?, height?, owner?, task?})` returns a
  stable `session_id` and manifest path. Dimensions default to 1280 × 800.
  Keep the same `request_id` on retries. Conflicting parameters are rejected;
  a failed or stopped desktop is never replaced by retrying its creation.
  A retry returns the saved reservation. Use `get_session` for current health.
- `list_sessions()` and `get_session({session_id})` report lifecycle, health,
  windows, launched processes, ownership and attention status.
- `launch_app({session_id, argv?, profile?})` launches an argument array in the
  private application environment. A profile's arguments precede `argv`.
  `process_started: true` and `window_appeared: null` mean the process was
  spawned; use `list_apps` and `get_app_state` to establish window readiness.
- Existing tools, such as `list_apps({session_id})` and
  `get_app_state({session_id, app})`, address that exact session.
- `request_help({session_id, message})` sets **Needs you**. It never opens
  a window, changes selection or takes focus. Notifications default to off.
- `stop_session({session_id})` terminates that desktop and its launched
  application process groups, retaining a stopped record.
  `cleanup_session({session_id})` explicitly removes terminated session runtime
  files and hides its record. If the supervisor is still exiting, retry
  cleanup after it stops. Its creation retry key remains reserved.

Agent-created desktops always use the headless backend. Creation and launch
open no host window. When you want to watch or intervene, open:

```bash
./ncu manager
./ncu sessions                      # Inspect without opening a window
./ncu broker-config --limit 8       # Default number of retained active sessions
./ncu broker-config --notifications on  # Opt in to notify-send attention notices
```

To add **NCU Manager** to your desktop's application menu, run `./create-shortcut`.
It installs a per-user launcher and SVG icon under `$XDG_DATA_HOME` (normally
`~/.local/share`), using the resolved path of this checkout. Run it again after
moving the checkout to update the launcher.

The manager sidebar shows session names, ownership and attention status.
Select a session and open **Info** for details. The manager starts with no
selection. Selecting an agent-owned session lets you watch. Click **Agent**
or press **F12** to take control. The compositor revokes input permission,
including queued and ongoing agent actions. Press **F12** again to return control.
Switching sessions or losing focus releases held manual input and preserves human
ownership. Selecting a session focuses its desktop. For human-owned sessions,
input resumes automatically on selection or when the desktop view regains focus.
Closing the manager leaves sessions running.
Resizing the window scales the image. **Resolution** changes the actual
resolution and invalidates observations. **End session** terminates applications.
Clicking a session acknowledges its help request and clears its attention status,
including when that session is already selected.

Viewer connection setup is asynchronous and times out after three seconds;
session switching and Stop remain available while a desktop is unresponsive.
Each session supports one preview connection. If a standalone preview already
owns it, the manager displays an unavailable-viewer message; close that preview
and click **Retry connection** beneath the error. It never steals the preview connection or replaces
the session. Stopped sessions disappear from the manager list on its next refresh;
their records and diagnostic files remain available until explicit cleanup.
The manager briefly shows a toast when a listed session stops, adding “(by agent)”
for agent stops.
Failed sessions remain visible for inspection.
A compositor failure terminates the session applications. Helper or session-bus
failure retains the failed desktop for manual viewing and inspection; explicit
stop terminates its applications. A crashed supervisor is reported as failed
and explicit stop reaps its private processes.
Failed sessions continue to count toward the limit until stopped or cleaned up.

The registry and broker configuration live under `$XDG_STATE_HOME/ncu` (normally
`~/.local/state/ncu`). Its authenticated socket lives in `/tmp/ncu-broker-UID/`.
`NCU_STATE_DIR` and `NCU_BROKER_DIR` override these for isolated environments;
use the same values for MCP clients and the manager. Runtime directories and
registry files persist for diagnosis; no time-based cleanup runs automatically.

### Read-only web manager

Run the server on the NCU machine, using the same broker environment as your
MCP clients. It works without a host Wayland display.

```bash
./ncu web                             # 127.0.0.1:8080, prefer AV1 with H.264 fallback
./ncu web --listen 127.0.0.1:0        # Choose a free loopback port
./ncu web --fps 60                    # Target 60 FPS during motion
./ncu web --codec av1                 # Require hardware AV1
./ncu web --codec h264                # Require hardware H.264
./ncu web --vulkan                    # Require direct Vulkan Video, no FFmpeg
./ncu web --vaapi                     # Force the FFmpeg VA-API path
./ncu web --software                  # Opt into CPU encoding, still preferring AV1
```

Open the **complete private URL** printed on startup in a browser with WebCodecs
support for AV1 or H.264 decoding. Anyone with that URL and
network access to the listener can view all broker sessions. The page moves the
random token from the URL fragment into tab storage and sends it in the
Authorization header. Restarting the server invalidates the URL. The listener
accepts only loopback addresses and checks the requested host. For a remote
machine, run `ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 user@host` locally and
open the same URL. Keep the ports identical and the unencrypted HTTP listener
private.

Select a session to watch it. The list refreshes every two seconds. Viewing
leaves input ownership and help requests unchanged. Only the selected desktop
streams. Switching, disconnecting or hiding the tab releases the preview slot.
Returning to the tab resumes the paused preview. Each desktop accepts one
viewer across web tabs, the native manager and standalone previews. Close
the competing preview and retry if the slot is busy. Ctrl+C stops the web
server and leaves the sessions running.

With `--codec auto` (the default), NCU tries the browser's supported codecs
in AV1, H.264 order on Vulkan Video first. If neither produces a first frame
or DMA-BUF capture is unavailable, NCU tries the same codecs with FFmpeg
and VA-API. Select `--codec av1` or `--codec h264` to restrict the codec.
The backend options above are mutually exclusive and can be combined with
either codec. CPU encoding always requires `--software`. Session Information
shows the negotiated codec, backend and frame rate target. These stay fixed
across resizes. Retry a failed stream to renegotiate.

`--fps` accepts an integer from 1 to 60 and defaults to 30. All backends
capture on damage. The actual frame rate depends on desktop activity,
compositor refresh, encoder and browser performance, and available bandwidth.
Regular keyframes are spaced two seconds apart at the target rate.

The direct path needs a Vulkan 1.3 device on the session's render node with
the selected Vulkan Video encode extension, NV12 support and linear RGB
DMA-BUF sharing. Rust manages Wayland capture, synchronization with the
compositor, streaming and encoder lifetime. The native backend in
`rust/ncu-viewer/src/web/vulkan/` calls the Vulkan API directly. A compute
shader converts the shared buffer to limited-range BT.709 NV12, padding
edges on the GPU. When supported, it writes luma and chroma directly into
the two planes of the encoder image. Otherwise Vulkan copies the converted
pixels from an intermediate GPU buffer. Set `NCU_WEB_BUFFER_COPY=1` to
force this compatibility path. Only compressed packets are read back for HTTP.
The encoder uses one reference frame and no frame reordering. After about 300 ms without damage, it reuses the GPU
image for one sharper keyframe (AV1 QIndex 90 to 30 or H.264 QP 23 to 10,
subject to device limits). This costs a brief bandwidth spike, then encoding
stops until the desktop changes. At low frame rates the refresh can wait
for the next capture request. To regenerate both embedded shaders after
editing `nv12.comp`, run these commands in the Vulkan source directory.

```bash
glslc -O nv12.comp -o nv12.spv
glslc -O -DDIRECT nv12.comp -o nv12-direct.spv
```

FFmpeg backends use shared-memory capture. VA-API needs `av1_vaapi` or
`h264_vaapi`, and CPU encoding needs `libaom-av1` or `libx264`. FFmpeg H.264
also requires `-stats_mux_pre` and `-stats_mux_pre_fmt` for frame boundaries.

After idle or a long stall, the schedule restarts without trying to catch
up on missed frames. Vulkan alternates between two capture buffers and two NV12 images.
If an encode runs past the next capture deadline, capture and conversion
can start on the other slot. Only one frame can be prepared ahead. The
encoder, reference pictures and compressed output stay ordered. FFmpeg
continues to process one frame at a time.

For per-frame Vulkan timings, run `NCU_WEB_TIMING=1 ./ncu web --vulkan`.
The server logs `conversion=planes` or `conversion=buffer` during setup.
After negotiation, stderr shows the compositor timestamp, capture and
DMA-BUF waits, submission through packet assembly, and socket write time.
`age_us` measures output commit through socket write, excluding playback.
`late_us` reports how far the write ran past the next capture deadline.
`capture_ahead` and `conversion_ahead` indicate whether the previous frame
was still pending when each stage started. GPU conversion (including any
copy) and encoding durations are in nanoseconds, or zero when timestamps
are unavailable. Idle refreshes are excluded.

Bandwidth does not adapt to network conditions. The web viewer exposes no
input, clipboard, audio or session management API for changing session state.

Run `/usr/bin/python3 tests/web_manager.py` for software integration tests.
Append `--vulkan` or `--vaapi` to test hardware, and optionally `--codec av1`
or `--codec h264` to test a single codec. Pass `--fps 60` to check the longer
keyframe interval and codec levels. Tests use a disposable broker and
FFmpeg as an independent decoder. The Vulkan test blocks FFmpeg in the server
and checks decoded colors across a keyframe boundary and after resize,
plus idle refinement and resumed playback.

### Session lifecycle and routing

The CLI in `src/ncu.py` starts supervisors through `src/session.py`. Each
supervisor in `src/supervisor.py` owns the live desktop and reports its state
and applications together. The broker and supervisors share the same-UID
Unix socket transport in `src/transport.py`.

The broker persists reservations and lifecycle transitions. Inspection probes
the supervisor outside the registry lock and discards results if the record
changed in the meantime. Ordinary desktop calls skip detailed inspection for
running sessions. The supervisor still checks its own lifecycle, and the
bridge checks the receipt epoch after acquiring the session's action lock.

## Application launch profiles

Define local profiles in `$XDG_CONFIG_HOME/ncu/profiles.json` (normally
`~/.config/ncu/profiles.json`), or set `NCU_PROFILES` before starting the broker:

```json
{
  "blender": {"argv": ["blender", "--factory-startup"]},
  "browser": {
    "argv": ["chromium", "--user-data-dir={profile_dir}", "--no-first-run"],
    "cwd": "{profile_dir}",
    "env": {"APP_CACHE_DIR": "{profile_dir}/cache"}
  }
}
```

`list_launch_profiles()` lists the configuration. `{profile_dir}` is a stable,
separate directory for each named profile in each session; `{runtime}` expands
to the private runtime. Arguments are passed directly without shell evaluation.
Profiles can supply arguments, a working directory and environment variables,
but cannot override private Wayland/D-Bus endpoints. Use application-specific
profile/socket options for apps that otherwise reuse a host instance; a private
D-Bus alone cannot isolate application-specific files and sockets.

## Standalone sessions and previews

The standalone CLI remains useful for a fixed manifest. These sessions are
independent of the broker registry. `start` now defaults to headless:

```bash
session=$(./ncu start)
./ncu launch --session "$session" -- blender --factory-startup
./ncu status --session "$session"
# Open a viewer only when desired:
./ncu preview --session "$session"
# Save your work in the viewer before closing it and stopping the apps.
./ncu stop --session "$session"
```

Use `session=$(./ncu start --backend wayland)` to open a native nested host window.
The launcher resolves the host socket to an absolute path **before** replacing
`XDG_RUNTIME_DIR`. It creates a separate mode-0700 runtime, compositor socket,
D-Bus session, accessibility bus, configuration directory and process identities.
Every application must be started with `ncu launch`. The manifest contains the
actual socket names, not guessed `wayland-0` paths. `DISPLAY` and inherited
`WAYLAND_SOCKET` are removed from application environments. Applications still
share your filesystem and UID; this is desktop input isolation, not an OS sandbox.

To explicitly open a preview alongside a standalone background session:

```bash
session=$(./ncu start --backend headless --preview --width 1280 --height 800)
./ncu launch --session "$session" -- blender --factory-startup
```

This creates a headless render session and an interactive GTK 4 preview. The
viewer captures into a reusable three-buffer pool and imports DMA-BUF textures
on compatible GPUs. It falls back to raw shared memory if GPU sharing is
unavailable. Live viewing uses no PNG files, base64, image decoding or polling
sleep: capture completion and the host window's frame clock drive updates. A
pending damage capture waits for changes, and the next capture waits for a free
buffer. There is no frame backlog. Agent observations still use PNG images.

Click **Take control** or press **F12** in the viewer to cancel agent actions and
use the mouse and keyboard. **Return to agent** / F12 releases manual input and
resumes agent access. Focus loss releases held input while preserving human
ownership; input resumes automatically when you focus or click the desktop view
again. Application pointer locks are mirrored to the host when available,
allowing continuous Blender orbit/pan. On unlock, the
preview restores the host cursor to the application's position and preserves
relative movement until the pointer leaves the preview, even if the host ignores
the restoration hint. Clicking or scrolling does not reposition the cursor.
Keyboard layouts come from GTK's host Wayland keyboard map. Host-reserved
shortcuts remain host shortcuts. IME composition and touch/tablet forwarding
are unavailable.

While you have control, use the clipboard buttons in the viewer header.

- **Send clipboard to session** puts host clipboard text on the session clipboard.
  After the viewer confirms the transfer, paste normally in the application,
  for example with Ctrl+V in an editor or Ctrl+Shift+V in a terminal.
- **Get clipboard from session** puts session clipboard text on the host
  clipboard. Copy in the session application first, then click the button.

Transfers support plain text up to 1 MiB. The viewer releases the clipboard
text it supplied to the session when you return control or disconnect.
Sending from the host requires a session started with the updated compositor.

To restore a minimized application while in manual mode, right-click an empty
area of the nested desktop, open **Windows**, and select the application.
Minimized windows appear in parentheses. **Alt+Tab** also switches to minimized
windows when the host forwards the shortcut. Start a new session to pick up
changes to the desktop menu.

The preview has its own Wayland connection, independent of serialized agent RPCs.
Closing, covering or minimizing it does not stop headless application rendering.
Only one preview can connect to a session at a time. Rebuild and start a new
session to use this feature with an older checkout's sessions. There is no automatic
backend/session switch after a failure.

```bash
./ncu preview --session "$session" --fullscreen
./ncu preview --session "$session" --shm  # Force raw shared-memory rendering
```

Building the viewer requires GTK 4.14 or later and GBM development packages.
The Fedora dependency script installs both. Set `NCU_PREVIEW_STATS` to a file path
to record frame count, buffer allocations and transport for diagnostics.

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

`ncu stop` stops the authenticated supervisor and its launched application groups.
After a supervisor crash, orphan cleanup authenticates private runtime environments
and pins process identities with pidfds; it never signals stale recorded PIDs. Runtime
logs and the manifest remain for diagnosis; stopped manifests never connect to
the host or start replacement sessions.

## Fixed-session Codex configuration

Use the manifest-free registration above for the default agent workflow.
For a temporary registration tied to the preview window:

```bash
./scripts/codex-preview.sh -- blender --factory-startup
```

The Bash wrapper starts a headless session, launches the supplied argument list,
registers `nested_computer_use` with its session path, and waits for the preview.
Closing the preview (or interrupting the wrapper) removes that registration and
stops the session, including its applications. It refuses to overwrite an existing
registration. Keep the wrapper running; force-killing it with SIGKILL or a system
crash cannot run its cleanup trap. Unlike `start --preview`, this wrapper owns the
preview's lifetime through `ncu preview --session ...`.

Registration changes affect Codex's saved configuration. An already-running
client may need a reload or restart to reflect them; removing the entry does not
itself disconnect an existing stdio client. Stopping NCU prevents further actions
against the session even if Codex still displays its tools.

Generate a configuration for the exact running session:

```bash
./scripts/codex-config.py "$session" > config/codex.local.toml
```

Add its `[mcp_servers.nested_computer_use]` table to your Codex configuration, or
register it with `codex mcp add nested_computer_use -- "$PWD/ncu" mcp
--session /absolute/path/session.json`. The generated snippet sets the stdio
command, arguments and timeouts; it does not edit your user configuration.
This follows the [official MCP configuration documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).
The server exposes `list_apps`, `get_app_state`, `click`, `type_text`, `press_key`,
`mouse_move`, `drag`, `scroll`, `set_value` and `select_text`. The short usage skill is in
[`skills/nested-computer-use/SKILL.md`](../skills/nested-computer-use/SKILL.md).

## Coordinates, observations and ownership

`type_text` accepts up to 128,000 Unicode code points per call; `press_key`
accepts a key/chord string up to 128 code points long. Its integer `duration_ms`
is 1–10,000 ms, default 150 ms for every application. Modifiers remain held
through the keypress. Cancellation, disconnect, takeover or resize releases
held keys and modifiers; long holds check revocation between short waits.
This duration does not apply to `type_text`. Typing sends at most 64
characters per batch, followed by a ping to the focused XDG application. The
next batch waits for that application's matching pong. There is no fixed
per-character sleep. Keymaps use 48 ordinary printable key positions, reserving
Tab and Return for actual control characters. This avoids browsers interpreting punctuation as
physical control keys. Maps are reused until those positions are exhausted,
with barriers around changes. A pong acknowledges client responsiveness,
not completed application edits; inspect the resulting observation before
continuing. Successful results include `text_input` delivery metadata.

Each pong has a one-second deadline; the whole typing operation has a 120-second
deadline including queue time. Typing pins keyboard focus for its input lease
and blocks other serialized actions while running. Takeover/cancellation remains available
between short waits. Timeout, focus loss, or cancellation stops further input
and may leave partial text. Inspect before retrying. Newlines and tabs remain
keyboard events and may trigger application actions. High per-key application
cost can still make large inputs exceed the deadline.

Run `./scripts/build.sh`, start a new session, and reconnect the MCP client to
load the code and schemas. The helper requires NCU control interface v5 or later; the interactive preview
requires v3. Generated/example MCP configurations allow 150 seconds per
tool call; update existing configurations to `tool_timeout_sec = 150` (larger
existing values also work). Local tool-call connections allow 140 seconds,
leaving headroom around the internal deadline for cleanup and observation.
See [the text input investigation](text-input-investigation.md) for live
timings, timeout behavior, and acknowledgement limits.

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
  Resize or takeover invalidates prior coordinate/element observations.
  `pointer` metadata reports compositor `locked`, `x`, `y` and `epoch`; positions
  are screenshot pixels. State refreshes on movement and constraint changes,
  and is invalidated on epoch changes. `mouse_move(app, dx, dy)` moves without
  holding a button, using screenshot-pixel deltas converted by output scale.
  It supports locked and unlocked pointers. While locked, absolute positioning
  (`click`, coordinate `scroll`, and drag start) fails before pressing buttons;
  use `mouse_move`. Confinement alone does not forbid absolute positioning.
  Relative drag motion also accounts for scale and supports Blender pointer locks.
- Actions serialize per session across MCP clients. Their enqueue epoch is retained through
  queues. Compositor-side arming is revoked on every ownership transition.
  F12 in the native window or GTK preview toggles ownership and is consumed. The title
  shows the session and current mode. Agent mode filters host keyboard, pointer
  and gestures; touch/tablet devices are not attached in this opt-in mode.
- The control, capture and virtual input globals are restricted to a Wayland agent client created from an inherited socketpair FD and one
  UID-authenticated preview connection on the private runtime socket. Each has
  a separate input lease: agent input requires agent mode, preview input requires
  manual mode. Ordinary applications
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

The GTK 3 fixture exposes all these interfaces. In the original validation
run, Blender **5.2.0** registered no AT-SPI application. The agent navigated
its viewport visually using screenshots and pointer input.

The public reference is pinned in `versions.json`, with its exact tool definition
source and license in `baseline/`. It is a provisional interface reference.
The original baseline environment lacked the installed Codex Computer Use
binary, so the baseline makes no claim of wire compatibility with it.
`baseline/installed-codex.json` records that gap. To capture schemas and
sample results on a machine with the binary installed, run the following
command. The ignored output directory may contain private screenshots.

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
Background-session tests cover retry-safe creation, broker restart, concurrent
MCP routing, agent death, manager selection and switching, preview contention,
resolution changes, limits and explicit cleanup. Further tests cover two MCP clients, takeover during a modifier drag, stale
coordinates, scale 2, AT-SPI reference invalidation, compositor failure and MCP
client death/EOF/cancellation. Results and screenshots are in `build/validation/`;
see [`VALIDATION.md`](../VALIDATION.md) for the recorded run and remaining limits.
