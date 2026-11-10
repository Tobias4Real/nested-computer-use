#!/usr/bin/env python3
"""Launch isolated labwc sessions and expose them through stdio MCP."""

import argparse, atexit, json, os, select, shutil, signal, socket, socketserver, stat, subprocess, sys, threading, time, uuid
from pathlib import Path
from bridge import Bridge

ROOT = Path(__file__).resolve().parent.parent
MAX_REQUEST_BYTES = 2 * 1024 * 1024
TOOL_CALL_TIMEOUT_SEC = 140
PROTECTED_APP_ENV = {
    "DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "LABWC_NCU_FD",
    "LABWC_NCU_PREVIEW_FD", "NCU_WAYLAND_FD", "GDK_BACKEND",
    "QT_QPA_PLATFORM", "SDL_VIDEODRIVER",
}


def preview_binary():
    """Explicit migration selector; a failed candidate never falls back."""
    implementation = os.environ.get("NCU_VIEWER", "c")
    if implementation not in ("c", "rust"):
        raise ValueError("NCU_VIEWER must be c or rust")
    return ROOT / "build" / ("ncu-preview-rust" if implementation == "rust" else "ncu-preview")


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
    m = read_session(path)
    with socket.socket(socket.AF_UNIX) as s:
        # Calls can queue behind text input. Allow its 120-second deadline plus
        # cleanup/observation even when this particular call is not type_text.
        s.settimeout(TOOL_CALL_TIMEOUT_SEC if payload.get("op") == "call" else 40)
        s.connect(m["bridge_socket"])
        s.sendall((json.dumps(payload) + "\n").encode())
        f = s.makefile("rb")
        line = f.readline(32 * 1024 * 1024)
        if not line:
            raise RuntimeError("Session bridge disconnected")
        return json.loads(line)


def stdio(path=None):
    from mcp import stdio as run
    run(path)


def launch_app(session, command, cwd=None, extra_env=None):
    env = os.environ.copy()
    for k in (
        "DISPLAY",
        "WAYLAND_SOCKET",
        "LABWC_NCU_FD",
        "LABWC_NCU_PREVIEW_FD",
        "NCU_WAYLAND_FD",
        "AT_SPI_BUS_ADDRESS",
    ):
        env.pop(k, None)
    if PROTECTED_APP_ENV.intersection(extra_env or {}):
        raise ValueError("Profile cannot override session endpoints/backends")
    env.update(session["app_env"])
    env.update(extra_env or {})
    log = open(
        Path(session["runtime"]) / f"app-{time.time_ns()}.log", "ab", buffering=0
    )
    p = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
        close_fds=True,
    )
    log.close()
    return p


def application_returncode(process):
    # Observe exits without reaping the group leader. Keeping that PID reserved
    # prevents a later stop from signalling an unrelated reused process group.
    info = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if info is None:
        return None
    return info.si_status if info.si_code == os.CLD_EXITED else -info.si_status


def serve(runtime, backend, width, height, host, metadata=None):
    for binary in (ROOT / "build/labwc/labwc", ROOT / "build/ncu-wayland"):
        if not os.access(binary, os.X_OK):
            raise RuntimeError(f"Missing executable {binary}; run scripts/build.sh")
    os.umask(0o077)
    runtime = Path(runtime)
    runtime.mkdir(mode=0o700, parents=True, exist_ok=False)
    private_env = os.environ.copy()
    for k in (
        "DISPLAY",
        "WAYLAND_SOCKET",
        "AT_SPI_BUS_ADDRESS",
        "DBUS_SESSION_BUS_ADDRESS",
        "LABWC_NCU_FD",
        "LABWC_NCU_PREVIEW_FD",
        "NCU_WAYLAND_FD",
    ):
        private_env.pop(k, None)
    private_env.update(
        XDG_RUNTIME_DIR=str(runtime),
        XDG_CONFIG_HOME=str(runtime / "config"),
        XDG_CURRENT_DESKTOP="labwc",
        NO_AT_BRIDGE="0",
        GTK_A11Y="always",
    )
    (runtime / "config").mkdir()
    shutil.copytree(ROOT / "config", runtime / "config/labwc")
    # Private bus prevents applications/AT-SPI from targeting existing host instances.
    bus = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
        env=private_env,
        stdout=subprocess.PIPE,
        text=True,
    )
    address = bus.stdout.readline().strip()
    if not address:
        raise RuntimeError("Private D-Bus startup failed")
    private_env["DBUS_SESSION_BUS_ADDRESS"] = address
    os.environ.update(private_env)
    pair = socket.socketpair()
    preview_listener = socket.socket(socket.AF_UNIX)
    preview_path = str(runtime / "preview.sock")
    preview_listener.bind(preview_path)
    preview_listener.listen(4)
    preview_listener.setblocking(False)
    lab_env = private_env.copy()
    lab_env.update(
        WLR_BACKENDS=backend,
        WLR_WL_OUTPUTS="1",
        WLR_HEADLESS_OUTPUTS="1",
        WLR_RENDERER="gles2",
        WLR_RENDER_DRM_DEVICE=os.environ.get("NCU_RENDER_NODE", "/dev/dri/renderD128"),
        NCU_SESSION_ID=runtime.name,
        LABWC_NCU_FD=str(pair[0].fileno()),
        LABWC_NCU_PREVIEW_FD=str(preview_listener.fileno()),
    )
    if backend == "wayland":
        lab_env["WAYLAND_DISPLAY"] = host
    else:
        lab_env.pop("WAYLAND_DISPLAY", None)
    log = open(runtime / "labwc.log", "ab", buffering=0)
    compositor = subprocess.Popen(
        [str(ROOT / "build/labwc/labwc"), "-V", "-C", str(runtime / "config/labwc")],
        env=lab_env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        pass_fds=(pair[0].fileno(), preview_listener.fileno()),
    )
    pair[0].close()
    preview_listener.close()
    helper_env = private_env.copy()
    helper_env["NCU_WAYLAND_FD"] = str(pair[1].fileno())
    helper_env.pop("WAYLAND_DISPLAY", None)
    helper = subprocess.Popen(
        [str(ROOT / "build/ncu-wayland")],
        env=helper_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
        bufsize=1,
        pass_fds=(pair[1].fileno(),),
    )
    pair[1].close()
    children = []
    child_info = []
    lifecycle = {"state": "running"}
    cleanup_lock = threading.Lock()
    cleaned = False

    def save_lifecycle():
        tmp = runtime / "lifecycle.tmp"
        tmp.write_text(json.dumps(lifecycle) + "\n")
        os.replace(tmp, runtime / "lifecycle.json")

    def cleanup():
        nonlocal cleaned
        with cleanup_lock:
            save_lifecycle()
            if not cleaned:
                cleanup_children()
                cleaned = True

    def cleanup_children():
        # Unreaped launch processes reserve group IDs, including exited leaders.
        # Signal groups before reaping, and run this cleanup only once.
        for p in children:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 2
        while any(application_returncode(p) is None for p in children) and time.monotonic() < deadline:
            time.sleep(.02)
        for p in children:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for p in children:
            p.wait()
        for p in (helper, compositor, bus):
            if p.poll() is None:
                p.terminate()
        for p in (helper, compositor, bus):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    atexit.register(cleanup)

    def stop(signum, frame):
        lifecycle.update(state="stopped", viewable=False)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    deadline = time.monotonic() + 10
    wl = None
    while time.monotonic() < deadline:
        if compositor.poll() is not None:
            raise RuntimeError("labwc failed; see labwc.log")
        sockets = [
            p for p in runtime.glob("wayland-*") if stat.S_ISSOCK(p.stat().st_mode)
        ]
        if len(sockets) == 1:
            wl = str(sockets[0])
            break
        time.sleep(0.05)
    if not wl:
        raise RuntimeError("Private Wayland socket never appeared")
    sid = runtime.name
    app_env = {
        k: private_env[k]
        for k in (
            "XDG_RUNTIME_DIR",
            "XDG_CONFIG_HOME",
            "XDG_CURRENT_DESKTOP",
            "DBUS_SESSION_BUS_ADDRESS",
            "NO_AT_BRIDGE",
            "GTK_A11Y",
        )
    }
    app_env.update(
        WAYLAND_DISPLAY=wl,
        GDK_BACKEND="wayland",
        QT_QPA_PLATFORM="wayland",
        SDL_VIDEODRIVER="wayland",
    )
    session = dict(
        schema=1,
        id=(metadata or {}).get("id", sid),
        name=(metadata or {}).get("name", sid),
        owner=(metadata or {}).get("owner", "local"),
        task=(metadata or {}).get("task", ""),
        runtime=str(runtime),
        host_wayland_socket=host,
        wayland_socket=wl,
        bridge_socket=str(runtime / "bridge.sock"),
        preview_socket=preview_path,
        render_node=lab_env["WLR_RENDER_DRM_DEVICE"],
        supervisor_pid=os.getpid(),
        compositor_pid=compositor.pid,
        helper_pid=helper.pid,
        backend=backend,
        app_env=app_env,
        created_at=time.time(),
    )
    bridge = Bridge(ROOT, session, helper)
    bridge.rpc("resize", width=width, height=height, scale=1)
    bridge.rpc("mode", agent=True)
    (runtime / "protocols.json").write_text(
        json.dumps(bridge.rpc("protocols"), indent=2) + "\n"
    )

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            import struct

            _, uid, _ = struct.unpack(
                "3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid():
                return
            finished = threading.Event()

            def watch_disconnect():
                while not finished.wait(0.05):
                    try:
                        if select.select([self.request], [], [], 0)[
                            0
                        ] and not self.request.recv(1, socket.MSG_PEEK):
                            if not finished.is_set():
                                bridge.rpc("mode", agent=False)
                            return
                    except (OSError, RuntimeError):
                        return

            try:
                q = json.loads(self.rfile.readline(MAX_REQUEST_BYTES))
                op = q.get("op")
                if lifecycle["state"] != "running" and op not in ("stop", "applications", "status"):
                    raise RuntimeError("Session is not running")
                if op == "call":
                    threading.Thread(target=watch_disconnect, daemon=True).start()
                if op == "call":
                    r = bridge.call(
                        q["name"], q.get("arguments", {}), q.get("expected_epoch")
                    )
                elif op == "status":
                    if lifecycle["state"] != "running":
                        raise RuntimeError(lifecycle.get("error", "Session stopped"))
                    r = bridge.metadata(bridge.status())
                elif op == "window":
                    if q.get("action") not in ("activate", "maximize", "minimize"):
                        raise ValueError("Unsupported window operation")
                    with bridge.action_lock:
                        st = bridge.status()
                        w = bridge.resolve(q["app"], st)
                        bridge.rpc("arm", epoch=st["epoch"])
                        try:
                            r = bridge.rpc(q["action"], id=w["id"], epoch=st["epoch"])
                        finally:
                            bridge.release(st["epoch"])
                elif op == "resize":
                    r = bridge.rpc(
                        "resize",
                        width=q["width"],
                        height=q["height"],
                        scale=q.get("scale", 1),
                    )
                elif op == "mode":
                    if q["mode"] not in ("agent", "manual"):
                        raise ValueError("Invalid mode")
                    r = bridge.rpc("mode", agent=q["mode"] == "agent")
                elif op == "launch":
                    command = q["command"]
                    if (
                        not isinstance(command, list)
                        or not command
                        or not all(isinstance(s, str) for s in command)
                    ):
                        raise ValueError("Expected command array")
                    with cleanup_lock:
                        if lifecycle["state"] != "running":
                            raise RuntimeError("Session is not running")
                        p = launch_app(session, command, q.get("cwd"), q.get("env"))
                        children.append(p)
                        info = dict(pid=p.pid, argv=command, cwd=q.get("cwd"), started_at=time.time())
                        child_info.append(info)
                    r = dict(**info, process_started=True, window_appeared=None,
                             readiness="process_started; observe to establish window/application readiness")
                elif op == "applications":
                    with cleanup_lock:
                        r = dict(state=lifecycle["state"], applications=[dict(info, returncode=p.returncode if cleaned else application_returncode(p)) for info, p in zip(child_info, children)])
                elif op == "stop":
                    lifecycle.update(state="stopped", viewable=False)
                    try:
                        bridge.rpc("mode", agent=False)
                    except Exception:
                        pass
                    cleanup()
                    r = dict(stopped=True)
                    threading.Thread(target=server.shutdown, daemon=True).start()
                else:
                    raise ValueError("Unknown local operation")
            except Exception as e:
                r = dict(isError=True, content=[dict(type="text", text=str(e))])
            finished.set()
            try:
                self.wfile.write((json.dumps(r) + "\n").encode())
            except BrokenPipeError:
                pass

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with Server(session["bridge_socket"], Handler) as server:
        manifest_tmp = runtime / "session.tmp"
        manifest_tmp.write_text(json.dumps(session, indent=2) + "\n")
        os.replace(manifest_tmp, runtime / "session.json")
        def monitor():
            while lifecycle["state"] == "running":
                failed = next((name for name, proc in (("compositor", compositor), ("helper", helper), ("bus", bus)) if proc.poll() is not None), None)
                if failed:
                    with cleanup_lock:
                        lifecycle.update(state="failed", error=f"Session {failed} exited", viewable=failed != "compositor")
                        save_lifecycle()
                    # Losing input/AT-SPI must not close a desktop that a human
                    # can still inspect. Helper disconnect already revokes input.
                    if failed == "compositor":
                        cleanup()
                    else:
                        try:
                            bridge.rpc("mode", agent=False)
                        except Exception:
                            pass
                    return
                time.sleep(.2)
        threading.Thread(target=monitor, daemon=True).start()
        server.serve_forever(poll_interval=0.2)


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
            __file__,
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
        from broker import private_dir
        private_dir(runtime)
    if manifest:
        # If the recorded supervisor is alive, a broken endpoint is an error;
        # never kill a recorded PID without authenticating its live identity.
        from broker import process_matches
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


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    start = sub.add_parser("start")
    start.add_argument("--backend", choices=["wayland", "headless"], default="headless")
    start.add_argument("--preview", action="store_true")
    start.add_argument("--width", type=int, default=1280)
    start.add_argument("--height", type=int, default=800)
    hidden = sub.add_parser("_serve")
    hidden.add_argument("runtime")
    hidden.add_argument("backend")
    hidden.add_argument("width", type=int)
    hidden.add_argument("height", type=int)
    hidden.add_argument("host")
    hidden.add_argument("metadata", nargs="?", default="{}")
    sub.add_parser("_broker")
    rpc_parser = sub.add_parser("_manager-rpc")
    rpc_parser.add_argument("payload")
    sub.add_parser("manager")
    sub.add_parser("sessions")
    config = sub.add_parser("broker-config")
    config.add_argument("--limit", type=int)
    config.add_argument("--notifications", choices=["on", "off"])
    managed = sub.add_parser("broker-call")
    managed.add_argument("name")
    managed.add_argument("--args", default="{}")
    for name in (
        "status",
        "mcp",
        "stop",
        "mode",
        "launch",
        "call",
        "preview",
        "resize",
    ):
        s = sub.add_parser(name)
        s.add_argument("--session", required=name != "mcp")
        if name == "preview":
            s.add_argument("--shm", action="store_true", help="Use raw shared-memory buffers instead of DMA-BUF")
            s.add_argument("--fullscreen", action="store_true")
            s.add_argument("--minimized", action="store_true")
        if name == "resize":
            s.add_argument("width", type=int)
            s.add_argument("height", type=int)
            s.add_argument("--scale", type=int, default=1)
        if name == "mode":
            s.add_argument("mode", choices=["agent", "manual"])
        if name == "launch":
            s.add_argument("command", nargs=argparse.REMAINDER)
        if name == "call":
            s.add_argument("name")
            s.add_argument("--args", default="{}")
            s.add_argument(
                "--image",
                help="Save returned image; omit image data from printed result",
            )
    a = p.parse_args()
    if a.cmd == "start":
        print(start_session(a.backend, a.width, a.height, a.preview))
    elif a.cmd == "_serve":
        serve(a.runtime, a.backend, a.width, a.height, a.host, json.loads(a.metadata))
    elif a.cmd == "_manager-rpc":
        from broker import broker_request
        print(json.dumps(broker_request(json.loads(a.payload))))
    elif a.cmd == "_broker":
        from broker import serve_broker
        serve_broker()
    elif a.cmd in ("sessions", "broker-call", "manager", "broker-config"):
        from broker import broker_request, state_dir, private_dir, ensure_broker
        if a.cmd == "broker-config":
            private_dir(state_dir())
            path = state_dir() / "config.json"
            config = json.loads(path.read_text()) if path.exists() else {}
            if a.limit is not None:
                if a.limit < 1:
                    raise ValueError("Session limit must be positive")
                config["session_limit"] = a.limit
            if a.notifications:
                config["notify_attention"] = a.notifications == "on"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(config, indent=2) + "\n")
            os.replace(tmp, path)
            print(json.dumps(config, indent=2))
        elif a.cmd == "manager":
            import fcntl
            from broker import broker_dir
            ensure_broker()
            manager_lock = open(broker_dir() / "manager.lock", "a")
            try:
                fcntl.flock(manager_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("NCU session manager is already open", file=sys.stderr)
                return
            os.set_inheritable(manager_lock.fileno(), True)
            binary = preview_binary()
            os.execv(str(binary), [str(binary), "--manager", str(ROOT / "ncu")])
        else:
            r = broker_request(dict(op="call", name="list_sessions" if a.cmd == "sessions" else a.name,
                                    arguments={} if a.cmd == "sessions" else json.loads(a.args)))
            print(json.dumps(r, indent=2))
            if r.get("isError"):
                sys.exit(1)
    elif a.cmd == "mcp":
        stdio(a.session)
    elif a.cmd == "preview":
        os.execv(
            "/usr/bin/python3", ["python3", str(ROOT / "src/preview.py"), a.session,
                *["--" + flag for flag in ("shm", "fullscreen", "minimized") if getattr(a, flag)]]
        )
    elif a.cmd == "stop":
        stop_session(a.session)
    else:
        q = dict(op=a.cmd)
        if a.cmd == "mode":
            q["mode"] = a.mode
        if a.cmd == "resize":
            q.update(width=a.width, height=a.height, scale=a.scale)
        if a.cmd == "launch":
            q["command"] = a.command[1:] if a.command[:1] == ["--"] else a.command
        if a.cmd == "call":
            q.update(name=a.name, arguments=json.loads(a.args))
        result = request(a.session, q)
        if a.cmd == "call" and a.image:
            import base64

            for block in result.get("content", []):
                if block["type"] == "image":
                    Path(a.image).write_bytes(base64.b64decode(block.pop("data")))
                    block["saved_to"] = a.image
        print(json.dumps(result, indent=2))
        if result.get("isError"):
            sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ncu: {e}", file=sys.stderr)
        sys.exit(1)
