"""Private runtime, session manifest and supervisor client."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import time
import uuid

from transport import exchange, TOOL_CALL_TIMEOUT_SEC

ROOT = Path(__file__).resolve().parent.parent
PROTECTED_APP_ENV = {
    "DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "LABWC_NCU_FD",
    "LABWC_NCU_PREVIEW_FD", "NCU_WAYLAND_FD", "GDK_BACKEND",
    "QT_QPA_PLATFORM", "SDL_VIDEODRIVER",
}


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077 or path.is_symlink():
        raise ValueError(f"Expected a private directory owned by you: {path}")


def process_matches(pid, runtime):
    try:
        return str(runtime).encode() in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False


def read_session(path):
    p = Path(path).resolve()
    m = json.loads(p.read_text())
    if m.get("schema") != 1 or Path(m["runtime"]).resolve() != p.parent:
        raise ValueError("Invalid session manifest")
    if p.stat().st_uid != os.getuid() or p.parent.stat().st_mode & 0o077:
        raise ValueError("Session directory must be owned by you, mode 0700")
    if (
        not Path(m["wayland_socket"]).is_absolute()
        or Path(m["wayland_socket"]).parent != p.parent
    ):
        raise ValueError("Invalid private Wayland path")
    if m["wayland_socket"] == m.get("host_wayland_socket"):
        raise ValueError("Host socket forbidden")
    return m


def request(path, payload):
    manifest = read_session(path)
    # Any tool can queue behind a 120-second text action.
    timeout = TOOL_CALL_TIMEOUT_SEC if payload.get("op") == "call" else 40
    return exchange(manifest["bridge_socket"], payload, timeout, "Session bridge")


def start_session(backend="headless", width=1280, height=800, preview=False, runtime=None, metadata=None):
    host = os.environ.get("WAYLAND_DISPLAY", "")
    host_runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if host and not os.path.isabs(host):
        host = os.path.join(host_runtime, host)
    if backend == "wayland" and (
        not os.path.isabs(host) or not Path(host).is_socket()
    ):
        raise ValueError(
            "An existing absolute host Wayland socket is required for the preview"
        )
    if not 320 <= width <= 7680 or not 240 <= height <= 4320:
        raise ValueError("Invalid dimensions")
    runtime = Path(runtime) if runtime else Path("/tmp") / f"ncu-{os.getuid()}-{uuid.uuid4().hex[:12]}"
    (ROOT / "build").mkdir(exist_ok=True)
    log = open(ROOT / "build/launcher.log", "ab", buffering=0)
    proc = subprocess.Popen(
        [
            "/usr/bin/python3",
            str(ROOT / "src/ncu.py"),
            "_serve",
            str(runtime),
            backend,
            str(width),
            str(height),
            host,
            json.dumps(metadata or {}),
        ],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    log.close()
    for _ in range(200):
        if (runtime / "session.json").exists():
            if preview:
                log = open(ROOT / "build/launcher.log", "ab", buffering=0)
                subprocess.Popen(
                    [
                        "/usr/bin/python3",
                        str(ROOT / "src/preview.py"),
                        str(runtime / "session.json"),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
                log.close()
            return runtime / "session.json"
        if proc.poll() is not None:
            raise RuntimeError(
                f"Session failed; see {runtime}/labwc.log and build/launcher.log"
            )
        time.sleep(0.05)
    proc.terminate()
    raise RuntimeError("Session startup timeout")


def stop_session(path, allow_missing=False):
    """Stop via the supervisor, or reap an orphaned private environment."""
    try:
        r = request(path, dict(op="stop"))
        if r.get("isError"):
            raise RuntimeError(r["content"][0]["text"])
        return
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    import re
    runtime = Path(path).resolve().parent
    if runtime.parent != Path("/tmp") or not re.fullmatch(r"ncu-" + str(os.getuid()) + r"-[0-9a-f]{12,32}", runtime.name):
        raise ValueError("Refusing orphan cleanup outside a private NCU runtime")
    if not Path(path).exists() and not allow_missing:
        raise ValueError("Session manifest does not exist")
    manifest = read_session(path) if Path(path).exists() else None
    if runtime.exists():
        private_dir(runtime)
    if manifest:
        # If the recorded supervisor is alive, a broken endpoint is an error;
        # never kill a recorded PID without authenticating its live identity.
        if process_matches(manifest["supervisor_pid"], runtime):
            raise RuntimeError("Supervisor is alive but its service is unavailable")
    marker = b"XDG_RUNTIME_DIR=" + str(runtime).encode()
    handles = []
    # pidfds pin identities across TERM/wait/KILL. Only processes with this
    # exact private runtime in their environment are eligible for orphan cleanup.
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        fd = None
        try:
            fd = os.pidfd_open(int(proc.name))
            if proc.stat().st_uid == os.getuid() and marker in (proc / "environ").read_bytes().split(b"\0"):
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                handles.append(fd)
                fd = None
        except (ProcessLookupError, PermissionError, FileNotFoundError):
            pass
        finally:
            if fd is not None:
                os.close(fd)
    if handles:
        deadline = time.monotonic() + 2
        remaining = list(handles)
        while remaining and time.monotonic() < deadline:
            ready, _, _ = select.select(remaining, [], [], max(0, deadline - time.monotonic()))
            remaining = [fd for fd in remaining if fd not in ready]
        for fd in remaining:
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for fd in handles:
            os.close(fd)
    if runtime.exists():
        (runtime / "lifecycle.json").write_text(json.dumps(dict(state="stopped", viewable=False)) + "\n")
