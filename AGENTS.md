# Project guide

Nested Computer Use exposes an isolated labwc Wayland desktop through MCP.
It supports nested Wayland and headless rendering with an interactive preview.
Isolation covers desktop input and session buses; applications share the user's
UID and filesystem.

## Architecture

- `ncu` invokes system Python's `src/ncu.py`: CLI, stdio MCP adapter, session
  supervisor, and local Unix socket service. The supervisor owns the compositor,
  private runtime/D-Bus environment, helper process, and launched applications.
  A `session.json` manifest identifies the session and its actual endpoints.
- `src/broker.py` persists the session registry, creates headless supervisors,
  routes explicit session IDs, and resolves local application launch profiles.
  `src/mcp.py` handles concurrent stdio calls with a queue per session and
  enqueue epochs; `ncu mcp --session` retains the fixed-session adapter.
- `src/schemas.py` defines MCP tools and argument validation. `src/bridge.py`
  implements them, serializes actions across clients, tracks observations, and
  exchanges newline-delimited JSON with the persistent C helper.
- `src/wayland.c` implements capture, window discovery/activation, and virtual
  input over Wayland. It connects to the compositor through an inherited
  socketpair, not the ordinary application socket.
- `patches/labwc-*.patch` adds compositor-side ownership, input leases, and
  privileged protocol filtering to pinned upstream labwc. `protocols/` contains
  committed XML build inputs, including the private NCU control protocol.
- `src/semantic.py` is a separate AT-SPI worker on the private session bus;
  accessibility support depends on what each application exposes.
- `src/preview.py` launches the Rust/libadwaita viewer in `rust/ncu-viewer` as
  `build/ncu-preview`, also used for the session manager. `shell.rs` owns GTK UI,
  `model.rs` selection generations and eligibility, and `broker.rs` cancellable
  GIO CLI RPCs. GtkBuilder layouts are embedded from XML. Python and the C agent
  helper remain separate.
- `viewer/mod.rs` owns the private Wayland connection, setup and capture;
  `viewer/input.rs` owns manual input and host relative-pointer/lock state;
  `viewer/render.rs` owns GBM/SHM allocations and GDK texture import;
  `viewer/ownership.rs` handles renderer release tickets. Native objects remain
  on GTK's thread. Renderer callbacks only release an atomic ticket, and retired
  allocations remain alive on GTK's thread until textures release them.
  `viewer/ffi.rs` and generated Rust protocol calls bind native ABIs directly.
  Generated C protocol metadata remains; no authored C viewer core remains.
  Never dispatch, roundtrip or disconnect GDK's borrowed host display.

## Invariants to preserve

- Broker-created sessions are headless. Viewing never changes ownership; only
  explicit takeover/return does. Help requests only set attention status.
  Never add a mutable current session to the agent API.
- Launch applications through `ncu launch` using the selected session's
  environment. Never fall back to host automation or silently replace a failed
  session. Ordinary application clients must not gain privileged protocols.
- Input requires the correct ownership mode and current epoch (the generation
  invalidated by takeover or resize). Preserve queued-action invalidation,
  cancellation, and held-input cleanup across Python, C, and compositor code.
- Screenshots cover the whole output; coordinates are screenshot pixels.
  Coordinate and accessibility references are observation-scoped. Use fresh
  captures and bounded waits; protocol synchronization or stable pixels alone
  do not establish application completion.

## Development

- Always run `./scripts/build-client.sh` after completing a user-requested change.
- `README.md` documents setup and operation. Use system `/usr/bin/python3` for
  distro-provided GI/AT-SPI bindings; dependencies are listed in
  `scripts/install-deps-fedora.sh`.
- `./scripts/build.sh` builds pinned, patched labwc, C clients and the Rust candidate.
  `./scripts/build-client.sh` rebuilds only clients and generated protocols.
  `vendor/` and `build/` are ignored working/generated directories: persist
  compositor changes in the patch. Keep protocol XML, its patch copy, and
  hashes in `versions.json` consistent when changing the control protocol.
- Cargo builds use `rust/Cargo.lock` with `--locked`; the toolchain is pinned in
  `rust-toolchain.toml` (minimum Rust 1.85). Keep direct dependencies minimal.
  GTK >= 4.14 and libadwaita >= 1.4 are the UI floors. Run Cargo fmt, Clippy
  and tests; `validate.sh` includes these, the Rust production ownership/race tests, direct
  DMA-BUF/SHM interoperability tests and the production Rust UI. `NCU_VIEWER=rust`
  is accepted for compatibility; C selection is no longer supported.
- Quick checks: `/usr/bin/python3 tests/unit.py`. Full integration validation:
  `./scripts/validate.sh` after building; it requires graphics and application
  dependencies. Tests use isolated sessions, never real host input; artifacts
  go to `build/validation/`.
- Start a fresh session and reconnect MCP clients when testing changed runtime
  code. See `VALIDATION.md` for historical results and `docs/` for investigations;
  consult current code for behavior that has evolved since those records.
