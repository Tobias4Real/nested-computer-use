"""Check manager reconnect eligibility against stale lifecycle metadata."""
from pathlib import Path
import shlex
import subprocess

ROOT = Path(__file__).resolve().parent.parent
binary = ROOT / "build/manager-lifecycle-test"
flags = shlex.split(subprocess.check_output([
    "pkg-config", "--cflags", "--libs", "gtk4", "wayland-client", "xkbcommon",
    "gbm", "libdrm", "json-c"], text=True))
subprocess.run([
    "cc", "-std=c11", "-O0", "-g", "-Wall", "-Wextra", "-Wno-unused-parameter",
    "-I" + str(ROOT / "build/protocols"), str(ROOT / "tests/manager_lifecycle.c"),
    *map(str, sorted((ROOT / "build/protocols").glob("*.c"))),
    "-o", str(binary), *flags, "-lm"], check=True)
subprocess.run([str(binary)], check=True, timeout=30)
