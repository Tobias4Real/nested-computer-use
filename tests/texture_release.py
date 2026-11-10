"""Exercise Rust production texture release under forced interleaving and reuse."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
subprocess.run([
    "cargo", "test", "--locked", "--manifest-path", str(ROOT / "rust/Cargo.toml"),
    "viewer::ownership", "--", "--nocapture",
], check=True, timeout=120)
