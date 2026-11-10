"""Exercise Rust production eligibility with stale terminal-session metadata."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
subprocess.run([
    "cargo", "test", "--locked", "--manifest-path", str(ROOT / "rust/Cargo.toml"),
    "model::tests::terminal_metadata_cannot_reconnect", "--", "--nocapture",
], check=True, timeout=120)
