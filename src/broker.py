"""UID-local persistent session registry; desktop actions stay in supervisors."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import uuid

from session import (ROOT, PROTECTED_APP_ENV, private_dir, process_matches,
                     read_session, request, start_session, stop_session)
import transport
from schemas import BY_NAME, MANAGED_BY_NAME, validate


def broker_dir():
    return Path(os.environ.get("NCU_BROKER_DIR", f"/tmp/ncu-broker-{os.getuid()}"))


def state_dir():
    return Path(os.environ.get("NCU_STATE_DIR", str(Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "ncu")))


def exchange(payload):
    reply = transport.exchange(broker_dir() / "broker.sock", payload,
                               transport.TOOL_CALL_TIMEOUT_SEC + 10, "Broker")
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply


def ensure_broker():
    private_dir(broker_dir())
    private_dir(state_dir())
    # Serialize startup across independently registered MCP clients and the UI.
    with open(broker_dir() / "startup.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return exchange(dict(op="ping"))
        except (OSError, RuntimeError):
            pass
        with open(state_dir() / "broker.log", "ab", buffering=0) as log:
            proc = subprocess.Popen(["/usr/bin/python3", str(ROOT / "src/ncu.py"), "_broker"],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                return exchange(dict(op="ping"))
            except (OSError, RuntimeError):
                if proc.poll() is not None:
                    break
                time.sleep(.05)
        raise RuntimeError(f"Broker startup failed; see {state_dir() / 'broker.log'}")


def broker_request(payload):
    # A dying broker can still accept a connection. Recover on a harmless
    # ping, never by replaying a possibly dispatched desktop operation.
    pong = ensure_broker()
    return pong if payload.get("op") == "ping" else exchange(payload)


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

    def _transition(self, sid, state, *, expected=None, **changes):
        """Replace lifecycle records under the lock. A stale probe cannot commit."""
        with self.lock:
            current = self.records[sid]
            if expected is not None and current is not expected:
                return current
            old = current["state"]
            if old == "cleaned" and state != old:
                return current
            if old == "stopped" and state not in ("stopped", "cleaned"):
                return current
            updated = dict(current, state=state, **changes)
            if state == "running":
                updated.pop("error", None)
                updated.pop("viewable", None)
            elif state in ("stopped", "cleaned"):
                updated.update(viewable=False, attention=None)
            if updated != current:
                self.records[sid] = updated
                self.save()
            return self.records[sid]

    @staticmethod
    def _probe(record):
        """Obtain live details without holding the registry lock or changing it."""
        path = record["manifest"]
        try:
            details = request(path, dict(op="status", include_applications=True))
            if details.get("isError"):
                raise RuntimeError(details["content"][0]["text"])
            # Older supervisors ignore include_applications. If the desktop
            # stopped between calls, discard the earlier window snapshot.
            if "applications" not in details:
                apps = request(path, dict(op="applications"))
                if apps["state"] != "running":
                    return dict(state=apps["state"], applications=apps)
                details["applications"] = apps
            return details
        except (OSError, RuntimeError, ValueError) as exc:
            try:
                life = json.loads((Path(path).parent / "lifecycle.json").read_text())
            except FileNotFoundError:
                life = {}
            if life.get("state") in ("stopped", "failed"):
                if life["state"] == "failed" and isinstance(exc, RuntimeError):
                    # Older failed supervisors can still enumerate processes.
                    try:
                        life["applications"] = request(path, dict(op="applications"))
                    except (OSError, RuntimeError):
                        pass
                return life
            if record["state"] == "starting" and time.time() - record["created_at"] < 20:
                return dict(state="starting")
            return dict(state="failed", error=str(exc), viewable=False)

    def inspect(self, sid):
        while True:
            with self.lock:
                if sid not in self.records:
                    raise ValueError("Unknown session_id")
                record = self.records[sid]
                if record["state"] in ("stopped", "cleaned"):
                    item = dict(self._transition(sid, record["state"]))
                    break
            details = self._probe(record)
            state = details.get("state", "running")
            changes = {}
            if state == "failed":
                changes = dict(error=details.get("error"), viewable=details.get("viewable", False))
            with self.lock:
                # A stop, cleanup or another inspection won the race. Never
                # combine its lifecycle with window data from an older probe.
                if self.records[sid] is not record:
                    continue
                item = dict(self._transition(sid, state, expected=record, **changes))
                if state not in ("stopped", "cleaned"):
                    item.update(details)
                break
        item["health"] = "healthy" if item["state"] == "running" else item["state"]
        item["status"] = "Needs attention" if item.get("attention") else item["state"]
        return item

    @staticmethod
    def _reservation(sid, item):
        return dict(session_id=sid, state=item["state"], manifest=item["manifest"])

    def create(self, args):
        params = dict(name=args["name"], width=args.get("width", 1280), height=args.get("height", 800),
                      owner=args.get("owner", "agent"), task=args.get("task", ""))
        if not args["request_id"].strip() or not params["name"].strip():
            raise ValueError("name and request_id must be nonempty")
        # Only probe unrelated sessions if a stop outside the broker could
        # free capacity. Recheck reservations and the limit after dropping the lock.
        refreshed = False
        while True:
            with self.lock:
                existing = next(((sid, r) for sid, r in self.records.items()
                                 if r["request_id"] == args["request_id"]), None)
                if existing:
                    sid, item = existing
                    if item["state"] == "cleaned":
                        raise ValueError("request_id belongs to a cleaned session; use a new request_id")
                    if item["parameters"] != params:
                        raise ValueError("request_id already used with different parameters")
                    break
                active = [sid for sid, r in self.records.items() if r["state"] not in ("stopped", "cleaned")]
                if len(active) < self.config()["session_limit"]:
                    sid = uuid.uuid4().hex
                    runtime = Path("/tmp") / f"ncu-{os.getuid()}-{sid}"
                    item = dict(id=sid, session_id=sid, **params, parameters=params, request_id=args["request_id"],
                                manifest=str(runtime / "session.json"), state="starting", created_at=time.time(), attention=None)
                    self.records[sid] = item
                    self.save()  # Reserve durably before spawning.
                    break
                if refreshed:
                    raise RuntimeError("Session limit reached; stop or clean up an abandoned session")
            for sid in active:
                self.inspect(sid)
            refreshed = True

        if existing:
            # After a broker restart no creator may remain to finish the reservation.
            if item["state"] == "starting":
                item = self.inspect(sid)
            return self._reservation(sid, item)
        try:
            start_session("headless", params["width"], params["height"], runtime=runtime,
                          metadata=dict(name=params["name"], owner=params["owner"], task=params["task"], id=sid))
        except Exception as e:
            self._transition(sid, "failed", expected=item, error=str(e))
            raise
        return self._reservation(sid, self._transition(sid, "running", expected=item))

    def stop(self, sid, stopped_by=None):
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
            if "stopped_at" not in self.records[sid]:
                self._transition(sid, "stopped", stopped_at=time.time(), stopped_by=stopped_by)
        return self.inspect(sid)

    def cleanup(self, sid):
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
        # Keep the retry key reserved even after explicit artifact cleanup.
        self._transition(sid, "cleaned", cleaned_at=time.time())
        return dict(session_id=sid, removed=True)

    def call(self, name, args, expected_epoch=None):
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
        with self.lock:
            path = self.path(sid)
            state = self.records[sid]["state"]
        # The supervisor checks its lifecycle on dispatch. Reconcile only
        # uncertain records, e.g. after broker restart or temporary RPC failure.
        if state != "running" and self.inspect(sid)["state"] != "running":
            raise RuntimeError("Session is not running; inspect its retained lifecycle record")
        if name == "launch_app":
            command, cwd, env = resolve_profile(args, Path(path).parent)
            r = request(path, dict(op="launch", command=command, cwd=cwd, env=env))
            return r if r.get("isError") else result(r)
        return request(path, dict(op="call", name=name, arguments=args, expected_epoch=expected_epoch))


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
    # A concurrent cleanup must never cause a launch to recreate the runtime.
    profiles_dir = runtime / "profiles"
    profiles_dir.mkdir(mode=0o700, exist_ok=True)
    directory = profiles_dir / hashlib.sha256(args.get("profile", "default").encode()).hexdigest()[:16]
    directory.mkdir(mode=0o700, exist_ok=True)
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
    if PROTECTED_APP_ENV.intersection(env):
        raise ValueError("Profile cannot override session endpoints/backends")
    return [expand(s) for s in argv], expand(profile["cwd"]) if "cwd" in profile else None, {k: expand(v) for k, v in env.items()}


def serve_broker():
    os.umask(0o077)
    private_dir(broker_dir())
    lock = open(broker_dir() / "daemon.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    registry = Registry()
    registry_lock = open(registry.directory / "registry.lock", "a")
    fcntl.flock(registry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    endpoint = broker_dir() / "broker.sock"
    endpoint.unlink(missing_ok=True)

    class Handler(transport.Handler):
        def error(self, exc):
            return dict(error=str(exc))

        def on_disconnect(self, q):
            if q.get("op") == "call" and q.get("name") in BY_NAME:
                path = registry.path(q["arguments"]["session_id"])
                return lambda: request(path, dict(op="mode", mode="manual"))

        def dispatch(self, q):
            op = q.get("op")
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
            return r

    with transport.Server(str(endpoint), Handler) as server:
        server.serve_forever(poll_interval=.2)
