#!/usr/bin/env python3
"""Launch isolated labwc sessions and expose them through stdio MCP."""

import argparse, atexit, queue, json, os, select, shutil, signal, socket, socketserver, stat, subprocess, sys, threading, time, uuid
from pathlib import Path
from bridge import Bridge
from schemas import TOOLS

ROOT = Path(__file__).resolve().parent.parent
MAX_REQUEST_BYTES = 2 * 1024 * 1024
TOOL_CALL_TIMEOUT_SEC = 140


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


def stdio(path):
    # Read continuously so EOF/cancellation revokes an action even during a long drag.
    incoming = queue.Queue()
    lock = threading.Lock()
    active = None
    closed = False
    cancelled = set()

    def reader():
        nonlocal closed
        try:
            for line in sys.stdin:
                try:
                    q = json.loads(line)
                except ValueError:
                    incoming.put(None)
                    continue
                if not isinstance(q, dict):
                    incoming.put({"_invalid_request": True})
                    continue
                if q.get("method") == "notifications/cancelled":
                    ident = q.get("params", {}).get("requestId")
                    with lock:
                        cancelled.add(ident)
                        revoke = active == ident
                    if revoke:
                        request(path, dict(op="mode", mode="manual"))
                    continue
                if q.get("method") == "tools/call":
                    try:
                        q["_ncu_epoch"] = request(path, dict(op="status")).get("epoch")
                    except Exception:
                        pass
                incoming.put(q)
        finally:
            with lock:
                closed = True
                revoke = active is not None
            if revoke:
                try:
                    request(path, dict(op="mode", mode="manual"))
                except Exception:
                    pass
            incoming.put(StopIteration)

    threading.Thread(target=reader, daemon=True).start()
    while True:
        q = incoming.get()
        if q is StopIteration:
            break
        ident = None
        try:
            if q is None:
                print(
                    json.dumps(
                        dict(
                            jsonrpc="2.0",
                            id=None,
                            error=dict(code=-32700, message="Parse error"),
                        )
                    ),
                    flush=True,
                )
                continue
            if (
                q.get("_invalid_request")
                or q.get("jsonrpc") != "2.0"
                or not isinstance(q.get("method"), str)
            ):
                print(
                    json.dumps(
                        dict(
                            jsonrpc="2.0",
                            id=q.get("id"),
                            error=dict(code=-32600, message="Invalid Request"),
                        )
                    ),
                    flush=True,
                )
                continue
            ident = q.get("id")
            method = q.get("method")
            params = q.get("params", {})
            if ident is None:
                continue
            if method == "initialize":
                versions = ["2024-11-05", "2025-03-26", "2025-06-18"]
                v = params.get("protocolVersion")
                r = dict(
                    protocolVersion=v if v in versions else versions[-1],
                    capabilities={"tools": {"listChanged": False}},
                    serverInfo={"name": "nested-computer-use", "version": "0.1.0"},
                    instructions="Control only the manifest session. Use get_app_state before coordinate actions. F12/local ncu mode provides takeover. Screenshots use output pixels.",
                )
            elif method == "ping":
                r = {}
            elif method == "tools/list":
                r = dict(tools=TOOLS)
            elif method == "tools/call":
                with lock:
                    if closed or ident in cancelled:
                        raise RuntimeError(
                            "MCP request cancelled/disconnected before dispatch"
                        )
                    active = ident
                try:
                    r = request(
                        path,
                        dict(
                            op="call",
                            name=params["name"],
                            arguments=params.get("arguments", {}),
                            expected_epoch=q.get("_ncu_epoch"),
                        ),
                    )
                finally:
                    with lock:
                        active = None
            else:
                print(
                    json.dumps(
                        dict(
                            jsonrpc="2.0",
                            id=ident,
                            error=dict(code=-32601, message="Method not found"),
                        )
                    ),
                    flush=True,
                )
                continue
            result = dict(jsonrpc="2.0", id=ident, result=r)
        except Exception as e:
            result = dict(
                jsonrpc="2.0", id=ident, error=dict(code=-32603, message=str(e))
            )
        print(json.dumps(result), flush=True)


def launch_app(session, command):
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
    env.update(session["app_env"])
    log = open(
        Path(session["runtime"]) / f"app-{time.time_ns()}.log", "ab", buffering=0
    )
    p = subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
        close_fds=True,
    )
    log.close()
    return p


def serve(runtime, backend, width, height, host):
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

    def cleanup():
        for p in children:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for p in (helper, compositor, bus):
            if p.poll() is None:
                p.terminate()
        for p in (helper, compositor, bus):
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()

    atexit.register(cleanup)

    def stop(signum, frame):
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
        id=sid,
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
                if op == "call":
                    threading.Thread(target=watch_disconnect, daemon=True).start()
                if op == "call":
                    r = bridge.call(
                        q["name"], q.get("arguments", {}), q.get("expected_epoch")
                    )
                elif op == "status":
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
                    p = launch_app(session, command)
                    children.append(p)
                    r = dict(pid=p.pid)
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
        (runtime / "session.json").write_text(json.dumps(session, indent=2) + "\n")
        server.serve_forever(poll_interval=0.2)


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    start = sub.add_parser("start")
    start.add_argument("--backend", choices=["wayland", "headless"], default="wayland")
    start.add_argument("--preview", action="store_true")
    start.add_argument("--width", type=int, default=1280)
    start.add_argument("--height", type=int, default=800)
    hidden = sub.add_parser("_serve")
    hidden.add_argument("runtime")
    hidden.add_argument("backend")
    hidden.add_argument("width", type=int)
    hidden.add_argument("height", type=int)
    hidden.add_argument("host")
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
        s.add_argument("--session", required=True)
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
        host = os.environ.get("WAYLAND_DISPLAY", "")
        host_runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if host and not os.path.isabs(host):
            host = os.path.join(host_runtime, host)
        if a.backend == "wayland" and (
            not os.path.isabs(host) or not Path(host).is_socket()
        ):
            raise ValueError(
                "An existing absolute host Wayland socket is required for the preview"
            )
        if not 320 <= a.width <= 7680 or not 240 <= a.height <= 4320:
            raise ValueError("Invalid dimensions")
        runtime = Path("/tmp") / f"ncu-{os.getuid()}-{uuid.uuid4().hex[:12]}"
        log = open(ROOT / "build/launcher.log", "ab", buffering=0)
        proc = subprocess.Popen(
            [
                "/usr/bin/python3",
                __file__,
                "_serve",
                str(runtime),
                a.backend,
                str(a.width),
                str(a.height),
                host,
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        for _ in range(200):
            if (runtime / "session.json").exists():
                if a.preview:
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
                print(runtime / "session.json")
                return
            if proc.poll() is not None:
                raise RuntimeError(
                    f"Session failed; see {runtime}/labwc.log and build/launcher.log"
                )
            time.sleep(0.05)
        proc.terminate()
        raise RuntimeError("Session startup timeout")
    elif a.cmd == "_serve":
        serve(a.runtime, a.backend, a.width, a.height, a.host)
    elif a.cmd == "mcp":
        stdio(a.session)
    elif a.cmd == "preview":
        os.execv(
            "/usr/bin/python3", ["python3", str(ROOT / "src/preview.py"), a.session,
                *["--" + flag for flag in ("shm", "fullscreen", "minimized") if getattr(a, flag)]]
        )
    elif a.cmd == "stop":
        m = read_session(a.session)
        # Authenticate live service before using its recorded PID; never kill by stale PID alone.
        request(a.session, dict(op="status"))
        cmdline = Path(f'/proc/{m["supervisor_pid"]}/cmdline').read_bytes()
        if str(Path(a.session).parent).encode() not in cmdline:
            raise RuntimeError("Supervisor identity mismatch")
        os.kill(m["supervisor_pid"], signal.SIGTERM)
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
