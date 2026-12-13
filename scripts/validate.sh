#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
/usr/bin/python3 -m compileall -q src tests
cargo fmt --manifest-path rust/Cargo.toml -- --check
cargo clippy --locked --manifest-path rust/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path rust/Cargo.toml
/usr/bin/python3 tests/unit.py
/usr/bin/python3 tests/viewer_interop.py
/usr/bin/python3 tests/background_sessions.py
if command -v ffmpeg >/dev/null && ffmpeg -hide_banner -encoders 2>/dev/null | grep -w libaom-av1 >/dev/null; then
    /usr/bin/python3 tests/web_manager.py
else
    echo "SKIP: web manager integration requires FFmpeg with libaom-av1"
fi
/usr/bin/python3 tests/input_events.py
/usr/bin/python3 tests/window_menu.py
/usr/bin/python3 tests/preview_startup.py
/usr/bin/python3 tests/preview_clipboard.py
/usr/bin/python3 tests/preview_integration.py
/usr/bin/python3 tests/helium_text.py
/usr/bin/python3 tests/text_input.py
exec /usr/bin/python3 tests/run_validation.py "$@"
