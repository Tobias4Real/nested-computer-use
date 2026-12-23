# Contributing to Nested Computer Use

For a bug report, include the commit, distribution, GPU and driver, host
compositor, affected application and steps to reproduce. Describe whether
the desktop was headless or nested and who owned input. Redact logs and
screenshots. See [SECURITY.md](SECURITY.md) for private reports.

## Build and test

Start with the [Fedora build instructions](docs/guide.md#build). Run commands
from the repository root. The Python tests invoke the compiled C helper.

```bash
./scripts/build.sh
/usr/bin/python3 tests/unit.py
cargo fmt --manifest-path rust/Cargo.toml -- --check
cargo clippy --locked --manifest-path rust/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path rust/Cargo.toml
```

GitHub Actions builds from source on Fedora and runs the Python and Rust unit
tests. For the graphics and application tests, use a local machine with GPU
render access and the full runtime dependencies.

```bash
./scripts/validate.sh
```

The suite runs the checks above after the build, exercises the manager,
clipboard, input and rendering paths on disposable desktops, and tests
Blender. It runs the two display-dependent Rust tests separately. Foot,
Helium with wl-clipboard, and FFmpeg with libaom-av1 or libx264 enable
additional coverage. Check the output for skips. See the
[web viewer tests](docs/guide.md#read-only-web-manager) for hardware encoding.

Keep test input inside disposable sessions. Never target your host desktop.
Use fresh sessions and reconnect clients after runtime changes. To test broker
changes, set both `NCU_STATE_DIR` and `NCU_BROKER_DIR` to new private paths in
the environment of the manager and clients. Keep validation artifacts under
`build/validation/` and inspect them for private information before sharing.

## Sending a change

- Include a regression test for behavior changes. For input work, cover
  interruption, stale observations and cleanup as well as successful actions.
- Keep compositor changes in `patches/`. The build fetches pinned upstream
  sources into the ignored `vendor/` directory. Update `versions.json` for
  protocol changes and keep the NCU XML copy in the labwc patch in sync.
- Run `./scripts/build-client.sh` after client changes. Run the full build
  after compositor or protocol changes. Cargo uses the committed lockfile.
- Describe the user-visible effect, checks you ran, and any untested hardware
  or optional dependencies in your pull request.

[Architecture and invariants](AGENTS.md) · [Operating guide](docs/guide.md)
