# Rust and libadwaita migration plan

Original proposal, 2026-11-10; at proposal time no runtime changes or new
dependencies had been installed. Based on that working tree, including its UI,
stopped-session notification, and desktop-launcher changes.

Implementation progress, current boundaries and outstanding release gates are
recorded in [rust-libadwaita-status.md](rust-libadwaita-status.md). The original
proposal below remains the historical scope/reference. The native Rust viewer
and default cutover are now implemented; see the status document for evidence
and explicitly excluded release checks.

## Recommendation and scope

Build the manager and standalone preview in Rust with GTK 4/libadwaita. Keep
Python for the CLI, broker, supervisor, MCP adapter, action orchestration, and
AT-SPI worker. Move the viewer's capture and manual-input implementation to Rust
after proving its native-library integration. Treat migration of the separate
agent Wayland helper as a later, optional project.

This targets the code where explicit ownership and typed state are useful,
without coupling a UI refresh to a rewrite of session orchestration. A single
language is not an acceptance criterion. Patched labwc remains C, and GTK,
Wayland, GBM, and xkbcommon remain native dependencies.

Do not first redesign the full UI in C/libadwaita and then rebuild it in Rust.
Use a temporary, narrow C viewer interface to deliver the Rust UI incrementally
if the feasibility work confirms that this is cheaper than a direct port.

## Existing boundaries worth preserving

- `src/preview.c` and `src/manager.inc.c`: approximately 1,765 lines combining
  widgets, manager state, asynchronous viewer setup, capture, texture ownership,
  host pointer locking, and manual input. These become the Rust UI/viewer.
- `src/wayland.c`: approximately 699 lines in a separate agent helper. It accepts
  newline-delimited JSON and connects only through `NCU_WAYLAND_FD`, an inherited
  authorized connection. This is a good subsequent replacement boundary.
- `src/{ncu,broker,mcp,bridge,schemas,semantic,preview}.py`: approximately 2,094
  lines. Retain these initially, including the small preview launcher.
- Manager operations currently invoke `ncu _manager-rpc` asynchronously. Retain
  this interface first rather than adding a second broker client implementation.
- The viewer uses the session's dedicated preview socket, independently of agent
  RPC serialization. Retain the separate connection and process topology.
- `scripts/build-client.sh` builds both native executables; `scripts/build.sh`
  also builds pinned, patched labwc. Add Cargo to these entry points rather than
  introducing a replacement compositor build system.

## Proposed implementation structure

Add a Cargo workspace under `rust/`, initially with one `ncu-viewer` package.
Use modules for the application shell, manager model, broker adapter, viewer
connection, rendering, input state, and native interop. Extract shared crates
only when the agent helper actually needs them; avoid a speculative framework.

Use the gtk-rs ecosystem: `gtk4`, `libadwaita`, `glib`, `gio`, and `gdk4-wayland`;
use `serde`/`serde_json` for the existing JSON interfaces. Evaluate
`wayland-client`/`wayland-scanner`, xkbcommon and GBM bindings in the feasibility
phase. Generate private protocol bindings from the committed XML, with no
protocol changes merely to accommodate Rust.

GTK/GLib owns the UI event loop. Integrate session Wayland readiness through a
GLib source with correct nonblocking read/dispatch/flush handling. Use async GIO
subprocess operations for manager RPCs. Do not add Tokio unless a demonstrated
requirement outweighs the cost of coordinating another runtime.

Keep GTK widgets and protocol objects on their designated thread. Texture
release can occur on a renderer thread: use a distinct buffer-lifetime object
and a thread-safe release notification, with protocol cleanup on its owning
thread. A reference-counted wrapper alone does not make native objects thread
safe. Retired viewers must retain backing storage until GTK releases every
texture, including during resize, disconnect, and session switching.

The session Wayland connection is owned by NCU; the host connection and surfaces
belong to GDK. Never disconnect, take ownership of, or independently run a
competing event dispatcher on GDK's borrowed connection. If Rust bindings cannot
express this interop cleanly, retain a small reviewed C shim for host pointer
locking/keymap access. Do not use unchecked `Send`/`Sync` implementations to
force it to compile. Document unsafe blocks, native handle ownership, callback
lifetimes, and the rule that panics cannot unwind through C callbacks.

## UI design

Use `AdwApplication`/`AdwApplicationWindow`, `AdwToolbarView`, and `AdwHeaderBar`.
Use `AdwOverlaySplitView` for the manager sidebar, with a sensible collapsed
layout at narrow widths. Keep the desktop picture unconstrained by form-style
content widths. Use `AdwToastOverlay` for stopped-session notifications and
`AdwStatusPage` for no selection, unavailable preview, and disconnected states.
Use ordinary GTK list widgets where appropriate; libadwaita need not replace
every widget. Store static layouts in GtkBuilder resources; no extra UI framework
or Blueprint requirement for this migration.

Retain explicit Take control and Return to agent actions, clear ownership and
attention indicators, Reconnect viewer, desktop-size controls, session details,
and Stop session. Distinguish resizing the window from resizing the actual
desktop. Retain stop attribution and failed-session diagnostics. Remove custom
CSS for standard borders, selection, and toasts where Adwaita supplies them.
Verify light, dark, high-contrast, keyboard navigation, and accessible labels.

Keep F12 and forwarding behavior compatible: host UI shortcuts must not consume
keys that belong to the nested application. Map pointer coordinates against the
actual image rectangle after header/sidebar changes, including letterboxing and
host scale. Never attach forwarding handlers to session-list or toolbar clicks.

Application registration must preserve independent standalone previews and the
manager's existing lock behavior. Begin with non-unique application instances
and the inherited manager lock rather than accidentally introducing global
D-Bus single-instance routing. Coordinate the application ID and icon with the
existing desktop launcher; launching the manager must still go through `ncu`.

## Delivery phases and gates

### 0. Record behavior and validation baseline

Run the existing build and suite on the supported Fedora environment with fresh
isolated sessions. Record any failures/skips before changing code. Capture
current manager behavior and viewer statistics for GPU and forced SHM paths:
frame progression, buffer allocations, idle/minimized behavior, CPU, memory,
input responsiveness, and setup timeout behavior. Use the same workloads and
hardware for later comparisons; agree numerical regression tolerances here.

Inventory command arguments, environment variables, manifest fields, JSON
responses/errors, exit statuses, and `NCU_PREVIEW_STATS` fields used by tests.
Preserve their semantics. Add focused coverage only for important untested
contracts, especially outstanding operations during session switching.

**Gate:** reproducible baseline, known skips, and a written contract checklist.

### 1. Prove Rust/native interoperability

Build a small Rust/libadwaita viewer prototype against a fresh disposable
session. Prove a real DMA-BUF frame, forced SHM capture, texture release after
disconnect, GTK-host keyboard-map access, and pointer-lock/relative-motion
integration. Confirm that Wayland event handling does not block GTK.

Pin compatible crate versions and a minimum Rust toolchain; commit `Cargo.lock`.
Retain GTK >= 4.14. A proposed libadwaita floor is 1.4 for the planned widgets;
confirm the selected bindings and actual APIs before fixing it. Do not raise
the GTK requirement accidentally through crate feature defaults.

Choose between direct Rust interop and a small C shim based on this evidence.
Time-box the investigation: if host interop is costly, keep that piece in C;
if the entire native port is uncertain, proceed with the Rust UI over the
existing viewer core and reassess after shipping it.

**Gate:** working GPU and SHM paths, explicit handle/thread ownership, and a
documented decision about the temporary C boundary. An SHM-only demo is not
enough to commit to replacing the current viewer.

### 2. Deliver the Rust/libadwaita application shell

If using the incremental C boundary, first extract the existing viewer into an
opaque instance API: connect/disconnect, attach display/input widget, request
takeover/return, and report status/failure. Keep it in the same process. Avoid
passing mutable structs, borrowed strings with unclear lifetimes, or Rust
references across that API. Do not build a new IPC service around it.

Implement the manager and standalone shell in Rust, retaining manager RPC via
the CLI and all existing launch options. Handle stale asynchronous replies with
session IDs and selection/connection generations; a response for a previous
selection must not update the active view. Cancel outstanding work on teardown.

Build a separate candidate executable while preserving the current default.
Add an explicit developer/test selector to exercise both implementations, never
an automatic fallback after failure. Preserve the manager lock descriptor across
launch and keep closing the UI independent of stopping sessions.

**Gate:** both UI modes pass manager and preview integration; a paused compositor
does not block switching or Stop; opening/selecting never takes control; empty,
failed, stopped, attention, and preview-contention states work. The Rust shell
with a small C core is a valid intermediate release.

### 3. Move viewer capture and input into Rust

Port in bounded steps: connection/setup and cancellation; SHM capture and
coordinate mapping; DMA-BUF allocation/import and buffer retirement; keyboard,
buttons, ownership and focus handling; relative pointer locking/restoration.
Keep the C-backed default until all paths reach parity. Share the tested Rust
native interop from phase 1 rather than maintaining a second prototype.

Represent connection state, ownership/arming, input epoch, and output generation
explicitly. Keep their distinctions: manual ownership is not the same as being
armed to forward input. Frame scheduling must retain the three-buffer bounded
pool, frame-clock/damage-driven updates, and GPU-to-SHM fallback. Returning an
old texture must never free or mark reusable a new viewer's buffer.

Replace the C-source-inclusion regressions in `tests/texture_release.*` and
`tests/manager_lifecycle.*` with tests of the Rust production ownership/state
code. Preserve the forced interleaving and terminal-state eligibility assertions;
do not merely delete those tests when their includes stop compiling. Keep
independent C input fixtures where they remain useful protocol clients.

**Gate:** all existing relevant integration passes, equivalent release-race
coverage, and comparable rendering/input performance. Switch the default only
after both standalone and manager modes pass. Delete superseded C implementation
and transitional glue once no longer needed; retain a narrowly justified native
shim if that is the better engineering result.

### 4. Optional: migrate the agent Wayland helper

Decide after the UI/viewer has stabilized. Proceed if the established Rust
protocol/ownership code materially simplifies the helper or avoids recurring
maintenance bugs. Otherwise retain the roughly 699-line C executable.

Replace it at the existing process boundary: same inherited authorized FD,
newline-delimited JSON, response/error shapes, PNG screenshot behavior, limits,
and shutdown behavior. Keep stdout exclusively for protocol responses. Reuse
protocol bindings and suitable input types, but do not merge viewer and agent
connections or serialize manual viewing behind agent RPCs.

Compare semantic results on separate fresh sessions, normalizing IDs/timing;
never send duplicate control actions to one live desktop to compare binaries.
Validate control protocol versions, epochs, input leases, keymaps, receiver-paced
text delivery, and native privilege filtering.

**Gate:** full integration parity, including cancellation, Unicode/Helium text,
failure and isolation tests, before making the Rust helper the default.

### 5. Reassess Python only if a concrete need emerges

Keep orchestration and AT-SPI in Python for this project. The isolated semantic
worker already has mature distro-provided bindings and bounded timeouts. A Rust
replacement must demonstrate equivalent private-bus discovery, text/actions,
observation-scoped references, and unsupported/timeout behavior first.

A future backend proposal should be motivated by measured bottlenecks,
maintenance problems, or a packaging requirement. It would need its own plan for
registry persistence, retry keys, cross-session concurrency, cancellation/EOF,
process identity/pidfd cleanup, and private environments. Do not hide that work
inside a UI migration or promise that this project eliminates Python.

## Validation and release requirements

Run `cargo fmt --check`, Clippy, and Rust unit tests for changed Rust packages.
Keep `/usr/bin/python3 tests/unit.py` and run `./scripts/validate.sh` for release
gates after building. The full script already runs the native lifecycle/race,
background-session, input-event, desktop-menu, preview, browser-text, and broader
session tests. Adapt it as implementation-specific tests move to Rust. Report
optional application skips explicitly; they do not establish parity.

Tests must continue using disposable sessions and a disposable nested test host
for viewer input. Start fresh supervisors and reconnect MCP after runtime
changes. Preserve these acceptance conditions throughout:

- Broker creation is headless; viewing and help never transfer ownership or
  silently open/focus another viewer. Agent calls always specify a session.
- Takeover/resize invalidate stale input; cancellation, EOF, focus loss, switching,
  and disconnect release held input according to current ownership rules.
  Switching away leaves the previous session manual/paused.
- Unresponsive sessions do not stall the UI or unrelated sessions. Preserve the
  current three-second viewer setup deadline and one-preview contention behavior.
- GPU and forced SHM rendering work at output scales 1 and 2, through resize,
  minimization, session switching, and compositor failure. No unbounded frame
  queue, buffer growth, or hidden PNG encoding in live viewing.
- Ordinary application clients cannot bind privileged protocols. Missing or stale
  endpoints fail without connecting to the host or replacing a session.
- Screenshots remain full-output pixels, references remain observation-scoped,
  and synchronization/pixel stability does not imply application completion.
- Stopped sessions cannot reconnect even with stale viewability metadata; failed
  but viewable desktops retain their diagnostic behavior. Closing the manager
  leaves sessions and applications alive.

Update the Fedora dependency installer with Rust/Cargo and libadwaita development
packages, keep the existing build entry points, and use locked Cargo dependency
resolution. Test the documented Toolbox build/host-runtime arrangement. Maintain
the existing production executable paths at cutover, CLI flags, shortcut/icon,
and diagnostic statistics. No new packaging format is required.

Document new build dependencies and final module boundaries in README/AGENTS,
and record validation in `VALIDATION.md`. Keep protocol XML, patch copies, and
`versions.json` unchanged unless a separately justified protocol change requires
updating all three. Rollback means deliberately selecting/rebuilding the prior
binary and restarting affected test sessions, never runtime failure fallback.

## Effort and stopping points

For one developer familiar with the repository and working on a supported
graphics environment, budget roughly 2–3 days for baseline/contract work and
2–4 days for the interoperability prototype. The Rust/libadwaita shell and
temporary viewer boundary are approximately another 5–8 days; a complete native
viewer port and its regression work approximately 8–15 days. Allow 2–4 days for
cutover, packaging, documentation, and final validation. These are planning
ranges, not measured implementation estimates; revise them after phase 1.

That is roughly 4–7 developer-weeks for the recommended UI/viewer project.
An optional Rust agent helper would add roughly 1–2 weeks, subject to its text
delivery and protocol tests. A complete Python rewrite is outside this estimate.

The first useful stopping point is a validated Rust/libadwaita UI over the
existing native core. The preferred endpoint is that UI plus a Rust viewer,
with Python orchestration and AT-SPI retained. Stop there unless the optional
helper migration offers a clear benefit.

## Planning limitations

Source and test wiring were inspected, but no build or integration suite was
run for this document. Cargo/rustc are available in the planning environment;
GTK, libadwaita, Wayland-client, and GBM development packages are not discoverable
through pkg-config. Binding compatibility and GPU interoperability therefore
remain explicit phase-1 checks, not verified claims.
