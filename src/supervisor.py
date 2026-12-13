"""Own the compositor, helper, private bus and applications for one session."""
import atexit
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time

from bridge import Bridge
from session import PROTECTED_APP_ENV, ROOT
import transport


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
    children = {}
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

    def applications():
        return dict(state=lifecycle["state"], applications=[
            dict(info, returncode=p.returncode if cleaned else application_returncode(p))
            for p, info in children.items()
        ])

    class Handler(transport.Handler):
        def error(self, exc):
            return dict(isError=True, content=[dict(type="text", text=str(exc))])

        def on_disconnect(self, q):
            if q.get("op") == "call" and lifecycle["state"] == "running":
                return lambda: bridge.rpc("mode", agent=False)

        def dispatch(self, q):
            op = q.get("op")
            if lifecycle["state"] != "running" and op not in ("stop", "applications", "status"):
                raise RuntimeError("Session is not running")
            if op == "call":
                r = bridge.call(
                    q["name"], q.get("arguments", {}), q.get("expected_epoch")
                )
            elif op == "status" and q.get("include_applications"):
                # Never hold cleanup_lock while waiting for the Wayland helper.
                metadata = bridge.metadata(bridge.status()) if lifecycle["state"] == "running" else {}
                with cleanup_lock:
                    r = dict(lifecycle, applications=applications())
                    if lifecycle["state"] == "running":
                        r.update(metadata)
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
                    info = dict(pid=p.pid, argv=command, cwd=q.get("cwd"), started_at=time.time())
                    children[p] = info
                r = dict(**info, process_started=True, window_appeared=None,
                         readiness="process_started; observe to establish window/application readiness")
            elif op == "applications":
                with cleanup_lock:
                    r = applications()
            elif op == "stop":
                with cleanup_lock:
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
            return r

    with transport.Server(session["bridge_socket"], Handler) as server:
        manifest_tmp = runtime / "session.tmp"
        manifest_tmp.write_text(json.dumps(session, indent=2) + "\n")
        os.replace(manifest_tmp, runtime / "session.json")
        def monitor():
            while lifecycle["state"] == "running":
                failed = next((name for name, proc in (("compositor", compositor), ("helper", helper), ("bus", bus)) if proc.poll() is not None), None)
                if failed:
                    with cleanup_lock:
                        if lifecycle["state"] != "running":
                            return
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
