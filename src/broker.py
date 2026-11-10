"""UID-local persistent session registry; desktop actions stay in supervisors."""
import fcntl
import json
import os
import select
from pathlib import Path
import shutil
import socket
import socketserver
import struct
import subprocess
import threading
import time
import uuid

from schemas import BY_NAME, MANAGED_BY_NAME, validate


def broker_dir():
    return Path(os.environ.get("NCU_BROKER_DIR", f"/tmp/ncu-broker-{os.getuid()}"))


def state_dir():
    return Path(os.environ.get("NCU_STATE_DIR", str(Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "ncu")))


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077 or path.is_symlink():
        raise ValueError(f"Expected a private directory owned by you: {path}")


def exchange(payload):
    from ncu import TOOL_CALL_TIMEOUT_SEC
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(TOOL_CALL_TIMEOUT_SEC + 10)
        s.connect(str(broker_dir() / "broker.sock"))
        s.sendall((json.dumps(payload) + "\n").encode())
        line = s.makefile("rb").readline(32 * 1024 * 1024)
        if not line:
            raise RuntimeError("Broker disconnected")
        r = json.loads(line)
        if "error" in r:
            raise RuntimeError(r["error"])
        return r


def ensure_broker():
    from ncu import ROOT
    private_dir(broker_dir())
    private_dir(state_dir())
    # Serialize startup across independently registered MCP clients and the UI.
    with open(broker_dir() / "startup.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            exchange(dict(op="ping"))
            return
        except (OSError, RuntimeError):
            pass
        with open(state_dir() / "broker.log", "ab", buffering=0) as log:
            proc = subprocess.Popen(["/usr/bin/python3", str(ROOT / "src/ncu.py"), "_broker"],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                exchange(dict(op="ping"))
                return
            except (OSError, RuntimeError):
                if proc.poll() is not None:
                    break
                time.sleep(.05)
        raise RuntimeError(f"Broker startup failed; see {state_dir() / 'broker.log'}")


def broker_request(payload):
    ensure_broker()
    return exchange(payload)


def result(value):
    return dict(content=[dict(type="text", text=json.dumps(value))], structuredContent=value, isError=False)


class Registry:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else state_dir()
        private_dir(self.directory)
        self.file = self.directory / "sessions.json"
        self.lock = threading.RLock()
        self.records = json.loads(self.file.read_text()) if self.file.exists() else {}

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self.records, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.file)

    def config(self):
        path = self.directory / "config.json"
        config = json.loads(path.read_text()) if path.exists() else {}
        limit = config.get("session_limit", 8)
        if type(limit) is not int or limit < 1:
            raise ValueError("session_limit must be a positive integer")
        return dict(session_limit=limit, notify_attention=config.get("notify_attention", False) is True)

    def path(self, sid):
        with self.lock:
            if sid not in self.records:
                raise ValueError("Unknown session_id")
            return self.records[sid]["manifest"]

    def inspect(self, sid):
        from ncu import request
        with self.lock:
            if sid not in self.records:
                raise ValueError("Unknown session_id")
            item = dict(self.records[sid])
        if item["state"] in ("running", "starting", "stopping", "failed"):
            try:
                st = request(item["manifest"], dict(op="status"))
                if st.get("isError"):
                    raise RuntimeError(st["content"][0]["text"])
                item.update(state="running", health="healthy", **st)
                item["applications"] = request(item["manifest"], dict(op="applications"))
            except Exception as e:
                # A pending create is observable, including after a broker restart.
                pending = item["state"] == "starting" and time.time() - item["created_at"] < 20
                life_path = Path(item["manifest"]).parent / "lifecycle.json"
                life = json.loads(life_path.read_text()) if life_path.exists() else {}
                state = life.get("state") if life.get("state") in ("stopped", "failed") else "starting" if pending else "failed"
                item.update(state=state, health=state, error=life.get("error", str(e)), viewable=life.get("viewable", False))
                if state == "failed":
                    try:
                        item["applications"] = request(item["manifest"], dict(op="applications"))
                    except OSError:
                        pass
        if item["state"] in ("stopped", "cleaned"):
            item["viewable"] = False
        item.setdefault("health", item["state"])
        item["status"] = "Needs attention" if item.get("attention") else item["state"]
        with self.lock:
            current = self.records.get(sid)
            if current and current["state"] == "starting" and item["state"] == "running":
                current["state"] = "running"
                self.save()
            elif current and current["state"] not in ("stopped", "cleaned") and item["state"] in ("stopped", "failed"):
                current.update(state=item["state"], error=item.get("error"), viewable=item.get("viewable", False))
                self.save()
            # Repair records written before stop cleared failed-session flags.
            if current and current["state"] in ("stopped", "cleaned") and current.get("viewable"):
                current["viewable"] = False
                self.save()
        return item

    def create(self, args):
        from ncu import start_session
        params = dict(name=args["name"], width=args.get("width", 1280), height=args.get("height", 800),
                      owner=args.get("owner", "agent"), task=args.get("task", ""))
        if not args["request_id"].strip() or not params["name"].strip():
            raise ValueError("name and request_id must be nonempty")
        # Probe health outside the registry lock; no live RPC ever holds it.
        with self.lock:
            ids = list(self.records)
        for sid in ids:
            if self.records[sid]["state"] != "cleaned":
                self.inspect(sid)
        with self.lock:
            for sid, item in self.records.items():
                if item["request_id"] == args["request_id"]:
                    if item["state"] == "cleaned":
                        raise ValueError("request_id belongs to a cleaned session; use a new request_id")
                    if item["parameters"] != params:
                        raise ValueError("request_id already used with different parameters")
                    return dict(session_id=sid, state=item["state"], manifest=item["manifest"])
            if sum(r["state"] not in ("stopped", "cleaned") for r in self.records.values()) >= self.config()["session_limit"]:
                raise RuntimeError("Session limit reached; stop or clean up an abandoned session")
            sid = uuid.uuid4().hex
            runtime = Path("/tmp") / f"ncu-{os.getuid()}-{sid}"
            item = dict(id=sid, session_id=sid, **params, parameters=params, request_id=args["request_id"],
                        manifest=str(runtime / "session.json"), state="starting", created_at=time.time(), attention=None)
            self.records[sid] = item
            self.save()  # Durable reservation before spawning; retries never create a second desktop.
        try:
            start_session("headless", params["width"], params["height"], runtime=runtime,
                          metadata=dict(name=params["name"], owner=params["owner"], task=params["task"], id=sid))
        except Exception as e:
            with self.lock:
                item.update(state="failed", error=str(e))
                self.save()
            raise
        with self.lock:
            item["state"] = "running"
            self.save()
        return dict(session_id=sid, state="running", manifest=item["manifest"])

    def stop(self, sid, stopped_by=None):
        from ncu import stop_session
        path = self.path(sid)
        with self.lock:
            if self.records[sid]["state"] in ("stopped", "cleaned"):
                return self.inspect(sid)
            if self.records[sid]["state"] == "starting":
                raise RuntimeError("Session is still starting; inspect it before stopping")
        # Even a failed helper may have live applications. The supervisor remains
        # available to stop them; never signal a stale manifest PID.
        stop_session(path, allow_missing=True)
        with self.lock:
            self.records[sid].update(state="stopped", stopped_at=time.time(), stopped_by=stopped_by,
                                     attention=None, viewable=False)
            self.save()
        return self.inspect(sid)

    def cleanup(self, sid):
        from ncu import request, read_session
        item = self.inspect(sid)
        if item["state"] == "cleaned":
            return dict(session_id=sid, removed=True)
        if item["state"] not in ("stopped", "failed"):
            raise ValueError("Stop the session before cleanup")
        path = Path(self.path(sid))
        if item["state"] == "failed":
            self.stop(sid)
            deadline = time.monotonic() + 5
            while path.exists() and process_matches(read_session(path)["supervisor_pid"], path.parent) and time.monotonic() < deadline:
                time.sleep(.05)
        # Refuse to erase a failed session while its supervisor/applications live.
        if path.exists():
            m = read_session(path)
            try:
                request(path, dict(op="applications"))
            except OSError:
                pass
            else:
                raise ValueError("Supervisor is still alive; stop the session before cleanup")
            if process_matches(m["supervisor_pid"], path.parent):
                raise ValueError("Supervisor is still terminating; retry cleanup shortly")
        expected = Path("/tmp") / f"ncu-{os.getuid()}-{sid}"
        if path.parent != expected:
            raise ValueError("Unexpected session runtime")
        if expected.exists():
            private_dir(expected)
            shutil.rmtree(expected)
        with self.lock:
            # Keep the retry key reserved even after explicit artifact cleanup.
            self.records[sid].update(state="cleaned", cleaned_at=time.time())
            self.save()
        return dict(session_id=sid, removed=True)

    def call(self, name, args, expected_epoch=None):
        from ncu import request
        if name not in MANAGED_BY_NAME:
            raise ValueError("Unknown tool")
        validate(MANAGED_BY_NAME[name]["inputSchema"], args)
        if name == "create_session":
            return result(self.create(args))
        if name == "list_sessions":
            with self.lock:
                ids = [sid for sid, r in self.records.items() if r["state"] != "cleaned"]
            return result(dict(sessions=[self.inspect(sid) for sid in ids]))
        if name == "list_launch_profiles":
            return result(dict(profiles=load_profiles()))
        args = dict(args)
        sid = args.pop("session_id")
        if name == "get_session":
            return result(self.inspect(sid))
        if name == "stop_session":
            return result(self.stop(sid, stopped_by="agent"))
        if name == "cleanup_session":
            return result(self.cleanup(sid))
        if name == "request_help":
            with self.lock:
                self.path(sid)
                self.records[sid]["attention"] = dict(message=args["message"], requested_at=time.time())
                self.save()
                label = self.records[sid]["name"]
            if self.config()["notify_attention"] and shutil.which("notify-send"):
                subprocess.Popen(["notify-send", "--", f"NCU: {label}", args["message"]],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return result(self.inspect(sid))
        path = self.path(sid)
        if self.inspect(sid)["state"] != "running":
            raise RuntimeError("Session is not running; inspect its retained lifecycle record")
        if name == "launch_app":
            command, cwd, env = resolve_profile(args, Path(path).parent)
            r = request(path, dict(op="launch", command=command, cwd=cwd, env=env))
            return r if r.get("isError") else result(r)
        return request(path, dict(op="call", name=name, arguments=args, expected_epoch=expected_epoch))


def process_matches(pid, runtime):
    try:
        return str(runtime).encode() in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False


def load_profiles():
    path = Path(os.environ.get("NCU_PROFILES", str(Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "ncu/profiles.json")))
    profiles = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(profiles, dict):
        raise ValueError("profiles.json must map names to profiles")
    return profiles


def resolve_profile(args, runtime):
    profile = {}
    if "profile" in args:
        profiles = load_profiles()
        if args["profile"] not in profiles:
            raise ValueError("Unknown launch profile")
        profile = profiles[args["profile"]]
    if not isinstance(profile, dict) or set(profile) - {"argv", "cwd", "env"}:
        raise ValueError("Profile fields: argv, cwd, env")
    # Each named profile has a separate directory within each session. Only
    # these literal placeholders expand; commands are never interpreted by a shell.
    import hashlib
    directory = runtime / "profiles" / hashlib.sha256(args.get("profile", "default").encode()).hexdigest()[:16]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    def expand(value):
        if not isinstance(value, str):
            raise ValueError("Profile values must be strings")
        return value.replace("{profile_dir}", str(directory)).replace("{runtime}", str(runtime))
    base = profile.get("argv", [])
    if not isinstance(base, list):
        raise ValueError("Profile argv must be an array")
    argv = base + args.get("argv", [])
    if not isinstance(argv, list) or not argv or not all(isinstance(s, str) and s for s in argv):
        raise ValueError("Provide a nonempty argv or a profile with argv")
    env = profile.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and "=" not in k for k in env):
        raise ValueError("Profile env must map variable names to strings")
    from ncu import PROTECTED_APP_ENV
    if PROTECTED_APP_ENV.intersection(env):
        raise ValueError("Profile cannot override session endpoints/backends")
    return [expand(s) for s in argv], expand(profile["cwd"]) if "cwd" in profile else None, {k: expand(v) for k, v in env.items()}


def serve_broker():
    from ncu import MAX_REQUEST_BYTES, request
    os.umask(0o077)
    private_dir(broker_dir())
    lock = open(broker_dir() / "daemon.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    registry = Registry()
    registry_lock = open(registry.directory / "registry.lock", "a")
    fcntl.flock(registry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    endpoint = broker_dir() / "broker.sock"
    endpoint.unlink(missing_ok=True)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            if struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
                return
            try:
                q = json.loads(self.rfile.readline(MAX_REQUEST_BYTES))
                op = q.get("op")
                finished = threading.Event()
                def watch_disconnect():
                    while not finished.wait(.05):
                        try:
                            if select.select([self.request], [], [], 0)[0] and not self.request.recv(1, socket.MSG_PEEK):
                                if not finished.is_set():
                                    request(registry.path(q["arguments"]["session_id"]), dict(op="mode", mode="manual"))
                                return
                        except Exception:
                            return
                if op == "call" and q.get("name") in BY_NAME:
                    threading.Thread(target=watch_disconnect, daemon=True).start()
                if op == "ping":
                    r = dict(pid=os.getpid())
                elif op == "call":
                    r = registry.call(q["name"], q.get("arguments", {}), q.get("expected_epoch"))
                elif op == "stop_session":
                    r = result(registry.stop(q["session_id"], stopped_by="user"))
                elif op == "route":
                    payload = q["payload"]
                    if payload.get("op") not in ("status", "mode", "resize"):
                        raise ValueError("Unsupported broker route")
                    r = request(registry.path(q["session_id"]), payload)
                elif op == "attention_clear":
                    with registry.lock:
                        registry.path(q["session_id"])
                        registry.records[q["session_id"]]["attention"] = None
                        registry.save()
                    r = dict(ok=True)
                else:
                    raise ValueError("Unknown broker operation")
            except Exception as e:
                r = dict(error=str(e))
            if "finished" in locals():
                finished.set()
            try:
                self.wfile.write((json.dumps(r) + "\n").encode())
            except BrokenPipeError:
                pass

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
    with Server(str(endpoint), Handler) as server:
        server.serve_forever(poll_interval=.2)
