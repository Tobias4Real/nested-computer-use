#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
/usr/bin/python3 -m compileall -q src tests
cargo fmt --manifest-path rust/Cargo.toml -- --check
cargo clippy --locked --manifest-path rust/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path rust/Cargo.toml
/usr/bin/python3 tests/unit.py
/usr/bin/python3 tests/manager_lifecycle.py
/usr/bin/python3 tests/texture_release.py
/usr/bin/python3 tests/viewer_interop.py
/usr/bin/python3 tests/background_sessions.py
/usr/bin/python3 tests/input_events.py
/usr/bin/python3 tests/window_menu.py
/usr/bin/python3 tests/preview_startup.py
/usr/bin/python3 tests/preview_clipboard.py
/usr/bin/python3 tests/preview_integration.py
/usr/bin/python3 tests/helium_text.py
/usr/bin/python3 tests/text_input.py
exec /usr/bin/python3 tests/run_validation.py "$@"
