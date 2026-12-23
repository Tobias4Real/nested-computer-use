#!/usr/bin/env python3
"""Launch isolated labwc sessions and expose them through stdio MCP."""

import argparse
import json
import os
from pathlib import Path
import sys

from session import ROOT, read_session, request, start_session, stop_session
from transport import MAX_REQUEST_BYTES, TOOL_CALL_TIMEOUT_SEC


def preview_binary():
    """The Rust viewer is the production UI; never recover by changing clients."""
    if os.environ.get("NCU_VIEWER", "rust") != "rust":
        raise ValueError("NCU_VIEWER must be rust; the superseded C viewer was removed")
    return ROOT / "build/ncu-preview"


def stdio(path=None):
    from mcp import stdio as run
    run(path)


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
    web = sub.add_parser("web", help="Serve the read-only session viewer on loopback")
    web.add_argument("--listen", default="127.0.0.1:8080", help="Loopback IP:port (default 127.0.0.1:8080)")
    web.add_argument("--fps", type=int, choices=range(1, 61), metavar="FPS", default=30,
                     help="Target frame rate, 1–60 (default 30)")
    web.add_argument("--codec", choices=["auto", "av1", "h264"], default="auto",
                     help="Prefer AV1 with H.264 fallback (auto), or require a specific codec")
    backend = web.add_mutually_exclusive_group()
    backend.add_argument("--vulkan", dest="backend", action="store_const", const="vulkan",
                         help="Require direct Vulkan Video and DMA-BUF capture")
    backend.add_argument("--vaapi", dest="backend", action="store_const", const="vaapi",
                         help="Use FFmpeg with VA-API")
    backend.add_argument("--software", dest="backend", action="store_const", const="software",
                         help="Use CPU encoding (libaom-av1 or libx264)")
    web.set_defaults(backend="auto")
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
        from supervisor import serve
        serve(a.runtime, a.backend, a.width, a.height, a.host, json.loads(a.metadata))
    elif a.cmd == "_manager-rpc":
        from broker import broker_request
        print(json.dumps(broker_request(json.loads(a.payload))))
    elif a.cmd == "web":
        from broker import broker_dir, ensure_broker
        ensure_broker()
        binary = str(preview_binary())
        os.execv(binary, [binary, "--web", str(broker_dir() / "broker.sock"), a.listen, a.codec,
                          a.backend, str(a.fps)])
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
