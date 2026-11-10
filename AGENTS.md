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
- `src/preview.py` launches the GTK viewer in `src/preview.c`. The viewer has its
  own authorized Wayland connection for capture and manual input, independent
  of agent RPC serialization. It uses DMA-BUF with shared-memory fallback.
  `src/manager.inc.c` embeds that viewer in a single session-manager window.
  Retired viewer contexts retain their buffers until GTK releases the textures.
- `rust/ncu-viewer` is the explicitly selected (`NCU_VIEWER=rust`) libadwaita
  manager/standalone candidate; C remains the default. `shell.rs` owns GTK UI,
  `model.rs` selection generations and eligibility, `broker.rs` cancellable GIO
  CLI RPCs, and `native.rs` the GTK-thread-only opaque C handle. Static layouts
  are embedded from GtkBuilder XML. `src/viewer-core.{c,h}` exposes the retained
  capture/input implementation in-process; it does not dispatch GDK's borrowed
  host display. Keep renderer-owned retired buffers alive across core teardown.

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
  and tests; `validate.sh` includes these and exercises the selected UI. Run
  it with both `NCU_VIEWER=c` and `NCU_VIEWER=rust` before any default cutover.
- Quick checks: `/usr/bin/python3 tests/unit.py`. Full integration validation:
  `./scripts/validate.sh` after building; it requires graphics and application
  dependencies. Tests use isolated sessions, never real host input; artifacts
  go to `build/validation/`.
- Start a fresh session and reconnect MCP clients when testing changed runtime
  code. See `VALIDATION.md` for historical results and `docs/` for investigations;
  consult current code for behavior that has evolved since those records.
