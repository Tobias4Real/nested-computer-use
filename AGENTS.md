# Project guide

Nested Computer Use exposes an isolated labwc Wayland desktop through MCP.
It supports nested Wayland and headless rendering with an interactive preview.
Isolation covers desktop input and session buses. Applications share the user's
UID and filesystem.

## Architecture

- `ncu` runs `src/ncu.py` with system Python for the CLI, session supervisor
  and local Unix socket service. The supervisor owns the compositor,
  private runtime/D-Bus environment, helper process, and launched applications.
  A `session.json` manifest identifies the session and its actual endpoints.
- `src/broker.py` persists the session registry, creates headless supervisors,
  routes explicit session IDs, and resolves local application launch profiles.
- `src/mcp.py` routes stdio calls through the broker. With `ncu mcp --session`
  it contacts the supervisor in the manifest directly. Per-session queues for
  receipt, dispatch and cancellation let the adapter record the input epoch
  before dispatch and revoke input while an action is running.
- `src/schemas.py` defines MCP tools and argument validation. The broker handles
  session management. `src/bridge.py` implements desktop tools, serializes
  actions across clients within a session, tracks observations, and
  exchanges newline-delimited JSON with the persistent C helper.
- `src/wayland.c` implements capture, window discovery/activation, and virtual
  input over Wayland. It connects to the compositor through an inherited
  socketpair separate from the application socket.
- `patches/labwc-0.9.6-ncu.patch` adds compositor-side ownership, input leases, and
  privileged protocol filtering to pinned upstream labwc. `protocols/` contains
  committed XML build inputs, including the private NCU control protocol.
- `src/semantic.py` is a separate AT-SPI worker on the private session bus.
  Accessibility support depends on what each application exposes.
- `ncu manager` takes the manager lock and launches `build/ncu-preview` directly.
  `ncu preview` uses `src/preview.py` to launch the same Rust/libadwaita binary
  for one manifest. In `rust/ncu-viewer/src/`, `shell.rs` owns the GTK UI,
  `model.rs` tracks selection generations and eligibility, and `broker.rs`
  runs cancellable GIO calls to `ncu _manager-rpc`. GtkBuilder layouts and
  icons are embedded from `rust/ncu-viewer/resources/`.
- `viewer/mod.rs` owns the private Wayland connection, setup and capture.
  `viewer/input.rs` handles manual input and host relative-pointer/lock state.
  `viewer/clipboard.rs` reads session selections via ext-data-control and
  publishes host text via NCU control v6.
- `viewer/render.rs` owns GBM/SHM allocations and GDK texture import.
  `viewer/ownership.rs` handles renderer release tickets. Native objects remain
  on GTK's thread. Renderer callbacks only release an atomic ticket, and retired
  allocations remain alive on GTK's thread until textures release them.
  `viewer/ffi.rs` and generated Rust protocol calls bind native ABIs directly.
  Never dispatch, roundtrip or disconnect GDK's borrowed host display.

## Invariants to preserve

- Broker-created sessions are headless. Keep `request_id` reserved across
  creation retries, failures, stops and cleanup. Require an explicit
  `session_id` for managed desktop calls. Never add a mutable current session.
  `request_help` sets attention and may notify if enabled. It must never open
  a viewer, select a session or take focus.
- Launch applications through MCP `launch_app` or `ncu launch` using the
  selected session's environment. Never fall back to host automation or
  silently replace a failed session. Ordinary application clients must not
  gain privileged protocols. Allow only one preview connection per session.
- Viewing preserves ownership. Viewer takeover and return to agent both
  require explicit action. Switching sessions or losing focus releases held
  manual input. Refocusing the desktop rearms input only in manual mode.
- Agent and preview input require the correct ownership mode and current
  epoch. Ownership changes and desktop resizes invalidate old leases and
  observations. Preserve queued-action invalidation, cancellation and held-input
  cleanup across Python, C, Rust and the compositor.
- Clipboard transfers require explicit user action in manual mode. Limit them
  to 1 MiB of plain text, reject stale transfers and release the viewer's
  session selection on return to agent or disconnect.
- Screenshots cover the whole output. Coordinates are screenshot pixels.
  Coordinate and accessibility references are observation-scoped. Use fresh
  captures and bounded waits. Protocol synchronization or stable pixels alone
  do not establish application completion.

## Development

- Always run `./scripts/build-client.sh` after completing a user-requested change.
- `README.md` documents setup and operation. Use system `/usr/bin/python3` for
  distro-provided GI/AT-SPI bindings. See `scripts/install-deps-fedora.sh`
  for dependencies.
- `./scripts/build.sh` builds patched labwc with pinned, statically linked
  wlroots and libsfdo, then runs `./scripts/build-client.sh`. The client script
  generates the C protocol metadata required by Cargo, builds the C helper
  `build/ncu-wayland` and installs the Rust viewer as `build/ncu-preview`.
  Rust is the only supported viewer. `NCU_VIEWER=rust` remains accepted.
- `vendor/` and `build/` are ignored. Persist compositor changes in `patches/`.
  Keep XML in `protocols/` consistent with its SHA-256 hashes in `versions.json`.
  For NCU control changes, update the XML copy in the labwc patch too and
  run the full build to rebuild the compositor.
- Cargo builds use `rust/Cargo.lock` with `--locked`. The toolchain is pinned in
  `rust-toolchain.toml` (minimum Rust 1.85). Keep direct dependencies minimal.
  GTK >= 4.14 and libadwaita >= 1.4 are the UI floors.
- Run `/usr/bin/python3 tests/unit.py` for quick checks. Run Cargo fmt, Clippy
  and tests with `--manifest-path rust/Cargo.toml`. After building, run
  `./scripts/validate.sh` for all these checks plus manager, ownership,
  DMA-BUF/SHM, clipboard and application integration tests. Full validation
  requires graphics and application dependencies. Use isolated sessions and
  never inject real host input. Artifacts go to `build/validation/`.
- Start a fresh session and reconnect MCP clients when testing changed runtime
  code. For broker changes, use fresh `NCU_STATE_DIR` and `NCU_BROKER_DIR`
  paths for both clients and manager so they start a separate test broker.
- See `VALIDATION.md` for historical results and `docs/` for investigations.
  Consult current code for behavior that has evolved since those records.
