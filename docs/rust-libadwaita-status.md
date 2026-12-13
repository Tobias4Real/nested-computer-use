# Rust/libadwaita implementation status

The manager and standalone viewer now use Rust/libadwaita, including capture,
buffer ownership and manual input. The production executable is
`build/ncu-preview`. The old C viewer, manager and transitional C core have been
removed. Python orchestration/AT-SPI and the separate C agent helper remain.

## Build and dependency decisions

Use `scripts/build.sh` / `scripts/build-client.sh` and locked Cargo resolution.
The direct crates remain `gtk4 0.9.7`, `libadwaita 0.7.2`, and `serde_json
1.0.145`. There are no added crates. GTK re-exports GLib/GIO. Rust 1.85 is pinned;
GTK 4.14 and libadwaita 1.4 remain the native floors.

`protocols.py` generates low-level Rust requests, listeners and owned event
records from the committed protocol XML and system Wayland XML. This small
build-time Python generator adds no Python package dependencies. Cargo runs
`wayland-scanner` in its own output directory to compile C interface metadata.
With native dependencies installed, `cargo test --locked --manifest-path
rust/Cargo.toml` works from a fresh checkout. The client script generates
separate protocol files for the C helper and integration tests.
The compositor build reads the labwc, wlroots and libsfdo commits from
`versions.json`.
Native GBM, xkbcommon and GDK Wayland integration use reviewed direct ABI calls.
No extra async runtime, host Wayland dispatcher or service is introduced.

## Ownership and module boundaries

- `shell.rs`: manager/standalone UI, responsive sidebar and controls, status
  pages, explicit actions and session details. The shell reacts to typed
  connection and size notifications after Wayland dispatch releases its borrow.
  Only the manager refreshes the broker list every second. Unchanged session
  rows keep their existing widgets.
- `model.rs`: selection generations, stale-reply suppression and lifecycle
  eligibility. Terminal sessions cannot reconnect with stale viewability.
- `broker.rs`: cancellable asynchronous CLI RPCs, bounded deadlines and teardown.
- `viewer/mod.rs` owns the GTK-thread lifecycle. A `SessionConnection` exists
  from the start of cancellable GIO setup through teardown. It owns the private
  display, protocol proxies and event source. Setup uses two asynchronous
  barriers and a three-second deadline. Disconnect releases clipboard objects,
  resets `CaptureState` and `ManualInput`, then drops the connection. `HostInput`
  keeps the host registry and keymap across session changes.
- `viewer/capture.rs` schedules frame-clock and damage-driven capture, selects
  reusable slots and falls back to shared memory when DMA-BUF import fails.
- `viewer/input.rs`: manual ownership/arming/epoch handling, borrowed GTK host
  keymap, repeat suppression, modifiers/buttons/scrolling, letterbox/scale
  mapping, relative motion, pointer locking and cursor restoration. An owned
  host `wl_pointer` records button boundaries alongside relative motion. Later
  motion stays queued until GTK handles the corresponding button, including
  buttons targeted at the toolbar/sidebar. GDK retains host-display dispatch;
  its borrowed seat/pointer and their listeners are never replaced.
- `viewer/render.rs`: three-slot GBM/SHM pool, DMA-BUF negotiation/import, SHM
  mapping/format/orientation and allocation retirement. Allocations retain their
  GBM device and file descriptors until the renderer releases their textures.
- `viewer/ownership.rs`: immutable renderer release tickets containing only an
  `Arc<AtomicBool>`. The release callback publishes availability and drops its
  own Arc; it never reads a mutable slot or frees a native object. Disconnect
  destroys session protocol objects first, then retires backing allocations on
  a GTK-thread GLib source until renderer leases finish. New connections get
  separate leases. There are no unchecked `Send`/`Sync` implementations.
- `viewer/ffi.rs`: native ABI declarations and protocol helpers. Generated
  callbacks append copied events to stable per-connection queues; mutable core
  state is processed after dispatch. No Rust core reference crosses a callback.

GDK owns the borrowed host connection, surface, pointer and keyboard map. The
viewer never dispatches, roundtrips or disconnects that connection. Only the
owned private session display gets a GLib fd source. All native resource cleanup
runs on GTK's thread, including allocations retained after viewer teardown.

## Preserved contracts and cutover

Manager RPC JSON, manifests, preview socket authorization and protocol XML are
unchanged. Opening/selecting/help remain observational. Takeover/return/F12,
input cleanup and epochs, independent agent/manual connections, bounded capture,
GPU-to-SHM fallback and statistics retain their existing semantics.

The executable keeps `--manager NCU` and
`PREVIEW_SOCKET SESSION_ID RENDER_NODE [--minimized] [--fullscreen] [--shm]`.
Invalid arguments exit 2; startup failure prints its diagnostic and exits 1.
An unavailable selection replaces any previous ownership label. Independent
standalone instances, the manager lock and window app_id `ncu-preview` remain.
Closing either UI leaves sessions and applications alive.

The default and explicit `NCU_VIEWER=rust` both use `build/ncu-preview`.
`NCU_VIEWER=c` is rejected because its implementation was removed. There is no
implicit fallback. Rollback requires deliberately rebuilding an earlier Git
revision and restarting affected viewers/sessions.

## Validation scope

Rust production tests replace the former C-source-inclusion lifecycle/race tests.
They cover terminal eligibility, stale generations, coordinate mapping,
release after disconnect/replacement, a forced pause inside the real production
release destructor after publication, and one million renderer releases.
`tests/viewer_interop.py` runs an otherwise ignored Rust integration test against
disposable sessions. It imports real DMA-BUF and SHM textures, retains them
across disconnect, downloads their pixels, reconnects while old storage is still
retained, and checks eventual retirement of their GBM device.

The normal validation entry point includes those direct interoperability checks
and the existing manager, preview, input, failure, isolation and application
integration suites. See `VALIDATION.md` for the final run and its limitations.

Additional container/Toolbox and accessibility qualification, and comparative
performance acceptance, were explicitly dropped at the user's request. No new
accessibility or container tests are added to the release path, and performance
thresholds do not gate cutover. The implementation still retains bounded buffers
and damage/frame-clock scheduling. Light/dark/high-contrast and narrow layouts
were exercised during development; minimum-version compilation was verified
against GTK 4.14.5/libadwaita 1.4.7. A complete minimum-version runtime suite was
not completed before the additional compatibility testing was stopped.
