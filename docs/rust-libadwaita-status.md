# Rust/libadwaita implementation status

The phase-2 candidate implements both UI modes in Rust/libadwaita over the
existing native capture/input core. It is explicitly selected, not the default.
The full native Rust viewer (phase 3) and default cutover are **not implemented**.
The optional agent helper and Python migrations remain out of scope.

## Build and dependency decisions

Use the existing `scripts/build.sh` / `scripts/build-client.sh` entry points.
They generate committed protocols' C bindings, build the C helper/default viewer,
and build/install the locked Cargo candidate as `build/ncu-preview-rust`.
Rust 1.85.0 is the pinned/minimum tested compiler. The binding versions are
`gtk4 0.9.7` (`v4_14`) and `libadwaita 0.7.2` (`v1_4`); features retain GTK 4.14
and libadwaita 1.4 native floors. Runtime tests used Fedora 45, GTK 4.24.1 and
libadwaita 1.10.0, not older native-library installations.

There are three direct crates: GTK, libadwaita, serde_json. GTK re-exports
GLib/GIO. Build glue uses the standard library to invoke the existing native
compiler, archiver and pkg-config, avoiding another build dependency. Cargo.lock
pins transitive GTK ecosystem dependencies. No Tokio, Blueprint, new protocol,
extra broker service, or independent Rust host-Wayland dispatcher is needed.

The feasibility decision is to retain the entire existing native viewer core
for this candidate, rather than ship an SHM-only rewrite or add unproven GBM,
xkbcommon and host-pointer bindings. Actual Rust-shell DMA-BUF import, forced
SHM, texture retirement during switching/disconnect, host keymap forwarding and
relative-pointer locking are exercised through that boundary. This establishes
the C-backed shell, not feasibility of a direct Rust capture/input port.

## Ownership and module boundaries

- `shell.rs`: non-unique AdwApplication/AdwApplicationWindow, toolbar/header,
  OverlaySplitView with narrow-width breakpoint, ToastOverlay, StatusPage,
  session list/details and explicit control/stop/resize/reconnect actions.
  GtkBuilder XML is compiled into the binary from `resources/window.ui`.
- `model.rs`: terminal-state eligibility and session/selection generations.
  Reconnect advances the generation too; a stale manifest read or operation
  completion cannot update another selection or reconnect an earlier viewer.
- `broker.rs`: cancellable asynchronous GIO subprocess calls to
  `ncu _manager-rpc`. Closing the shell cancels and terminates pending children;
  each call also has a 15-second deadline. List refreshes cannot overlap.
- `native.rs`: uniquely owned, non-Send/non-Sync opaque C handle. Only GTK's
  thread calls it. Widget getters add GObject references; connect copies C
  strings. No Rust callback or Rust reference is passed into C, and no unchecked
  Send/Sync implementation is used.
- `src/viewer-core.{c,h}`: one instance per process, sharing the existing
  `preview.c` capture/input implementation. It owns the private session display,
  its sources, controllers and authorized host protocol objects. It borrows
  GDK's host display and never dispatches, roundtrips or disconnects it. GDK
  handles the host registry events asynchronously. Destroy removes callbacks
  before releasing state. Renderer-held textures retain their original C buffer
  owners across teardown; the original forced-interleaving test remains active.

The inherited manager lock is untouched by the UI exec. NON_UNIQUE application
registration permits independent standalone previews. The window's Wayland
application ID remains `ncu-preview`; the desktop launcher still invokes `ncu`.
There is no automatic candidate fallback or D-Bus single-instance routing.

## Preserved contract checklist

- Launch: `--manager NCU` or `PREVIEW_SOCKET SESSION_ID RENDER_NODE` followed by
  any of `--minimized`, `--fullscreen`, `--shm`. Invalid arguments exit 2;
  connection/setup failure exits 1. Disconnect after successful setup closes
  a standalone preview normally. Manager failures remain in the window.
- `NCU_VIEWER=c|rust` explicitly selects the implementation in both Python
  launch paths. Default is `c`; unknown values fail. A missing candidate binary
  fails at exec, with no retry against the C viewer.
- `NCU_PREVIEW_STATS` remains optional. Fields retain their meaning:
  `session_id`, `frames`, `allocations`, `transport`, `width`, `height`, `mode`,
  `armed`, monotonic `time`, picture rectangle `view`, `pointer_phase`,
  `nested_locked`, `lock_changes`, and `lock_position`. Hidden status pages keep
  diagnostic reporting alive without scheduling capture.
- Preview manifests still use `preview_socket`, `runtime`, `id`, `render_node`.
  The manager validates the endpoint's parent runtime; the standalone launcher
  retains the existing manifest and supervisor status checks. Neither path
  defaults to the host endpoint or creates a replacement session.
- CLI manager RPC JSON remains unchanged: list_sessions envelope, stop_session,
  attention_clear, and route/resize. Errors remain visible. Selection generations
  suppress stale operation messages; current registry records gate connection.
- Viewing/help never transfer ownership. F12, explicit takeover/return, input
  arming/epochs, focus cleanup, and switching away leaving a desktop manual
  remain implemented in the shared core. Only the picture forwards normal
  input; sidebar and toolbar clicks do not.
- A three-second asynchronous setup deadline, one-preview contention handling,
  three-slot pool, damage/frame-clock capture, GPU-to-SHM fallback and pixel
  mapping remain in the production core. Window resize and desktop resize stay
  separate. Stopped/cleaned records cannot reconnect even with stale viewability;
  failed but viewable desktops retain their diagnostic/manual-view behavior.
- Closing a UI leaves sessions and launched applications alive. Protocol XML,
  compositor patch copies and versions.json are unchanged.

## Validation and remaining gates

See `VALIDATION.md` for commands, results and environment limitations. The
original baseline failed because the manager integration clicked an old row
position and later tried to select a terminal row removed from the active list.
Tests now target the actual layouts and stop a fresh selected desktop for the
focus-loss regression. C and Rust artifacts have separate directories.

`tests/viewer_resources.py` runs the same active/idle/minimized workload on both
implementations and both buffer transports, recording FPS, process CPU, RSS and
allocations. Its hardware-independent checks require bounded allocations and
no continuing frame stream while idle/minimized. These short samples do not
establish statistically significant performance equivalence. Before cutover,
repeat on the supported host/Toolbox hardware and agree numerical tolerances;
a suggested starting budget is at most 10% sustained FPS loss and no unbounded
RSS/buffer growth. This budget has not been agreed as a release requirement.

Still required before the preferred endpoint/default cutover:

1. Port connection, capture, buffer ownership and input state to Rust in bounded
   steps, proving direct native-library/thread ownership instead of adding
   unchecked cross-thread wrappers. Keep a narrow host shim if justified.
2. Replace C-source-inclusion tests only when the corresponding production code
   moves, preserving the forced release race and terminal-eligibility cases.
3. Validate light/dark/high-contrast, keyboard/accessibility and narrow layouts
   on supported desktop configurations, GTK 4.14/libadwaita 1.4 runtime floors,
   and the actual Toolbox-build/host-runtime arrangement.
4. Complete performance acceptance and all release checks with no unreported
   optional application skips. Deliberately switch executable paths only then;
   remove superseded C UI and glue after parity.

For rollback now, close the candidate and launch with `NCU_VIEWER=c`. If runtime
code changed, start fresh test sessions. Never silently recover a failed viewer
by changing session or implementation.
