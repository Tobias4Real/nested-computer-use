"""Concurrent stdio MCP adapter with explicit session routing and revocation."""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import threading
from schemas import TOOLS, MANAGED_TOOLS, BY_NAME, MANAGED_BY_NAME, validate


def stdio(path=None):
    from ncu import read_session, request
    from broker import broker_request
    fixed = path is not None
    if fixed:
        read_session(path)
    else:
        broker_request(dict(op="ping"))
    lock = threading.RLock()
    output = threading.Lock()
    closed = False
    cancelled = set()
    active = {}

    def route(sid, payload):
        return request(path, payload) if fixed else broker_request(dict(op="route", session_id=sid, payload=payload))

    def revoke(sid):
        try:
            route(sid, dict(op="mode", mode="manual"))
        except Exception:
            pass

    def send(value):
        with output:
            print(json.dumps(value), flush=True)

    def dispatch(q):
        ident = q["id"]
        try:
            method, params = q["method"], q.get("params", {})
            if method == "initialize":
                versions = ["2024-11-05", "2025-03-26", "2025-06-18"]
                v = params.get("protocolVersion")
                r = dict(protocolVersion=v if v in versions else versions[-1],
                         capabilities={"tools": {"listChanged": False}},
                         serverInfo={"name": "nested-computer-use", "version": "0.2.0"},
                         instructions=("Control only the manifest session. " if path else
                                       "Create headless sessions with retry-stable request_id. Pass session_id on every desktop call. ") +
                         "Observe before input. Human takeover requires explicit Return to agent. request_help never opens a viewer. Screenshots use output pixels; process start is not application readiness.")
            elif method == "ping":
                r = {}
            elif method == "tools/list":
                r = dict(tools=TOOLS if fixed else MANAGED_TOOLS)
            elif method == "tools/call":
                sid = q.get("_session")
                with lock:
                    if closed or ident in cancelled:
                        raise RuntimeError("MCP request cancelled/disconnected before dispatch")
                    active[ident] = sid
                try:
                    if q.get("_enqueue_error"):
                        raise ValueError(q["_enqueue_error"])
                    payload = dict(op="call", name=params["name"], arguments=params.get("arguments", {}), expected_epoch=q.get("_epoch"))
                    r = request(path, payload) if fixed else broker_request(payload)
                except Exception as e:
                    r = dict(isError=True, content=[dict(type="text", text=str(e))])
                finally:
                    with lock:
                        active.pop(ident, None)
            else:
                send(dict(jsonrpc="2.0", id=ident, error=dict(code=-32601, message="Method not found")))
                return
            send(dict(jsonrpc="2.0", id=ident, result=r))
        except Exception as e:
            send(dict(jsonrpc="2.0", id=ident, error=dict(code=-32603, message=str(e))))

    def prepare(q, lane):
        # Capture the receipt epoch independently of the action queue: later
        # calls must retain the old epoch while an earlier action is running.
        try:
            with lock:
                if closed or q["id"] in cancelled:
                    raise RuntimeError("MCP request cancelled/disconnected before receipt")
            if q.get("_session") is not None:
                q["_epoch"] = route(q["_session"], dict(op="status"))["epoch"]
        except Exception as e:
            q["_enqueue_error"] = str(e)
        lane.submit(dispatch, q)

    # Receipt and action queues are separate, ordered lanes per session. A
    # blocked receipt never prevents stdin from consuming cancellation or EOF.
    # Existing supervisor locks also serialize actions across MCP clients.
    lanes = {}
    receipts = {}
    controls = {}
    general = ThreadPoolExecutor(max_workers=8)
    try:
        for line in sys.stdin:
            try:
                q = json.loads(line)
            except ValueError:
                send(dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="Parse error")))
                continue
            if not isinstance(q, dict) or q.get("jsonrpc") != "2.0" or not isinstance(q.get("method"), str):
                send(dict(jsonrpc="2.0", id=q.get("id") if isinstance(q, dict) else None,
                          error=dict(code=-32600, message="Invalid Request")))
                continue
            if q["method"] == "notifications/cancelled":
                ident = q.get("params", {}).get("requestId")
                with lock:
                    cancelled.add(ident)
                    sid = active.get(ident)
                if sid is not None:
                    controls[sid].submit(revoke, sid)
                continue
            if q.get("id") is None:
                continue
            lane = general
            if q["method"] == "tools/call":
                try:
                    params = q.get("params", {})
                    name, args = params["name"], params.get("arguments", {})
                    catalog = BY_NAME if fixed else MANAGED_BY_NAME
                    validate(catalog[name]["inputSchema"], args)
                    sid = str(path) if fixed else args.get("session_id")
                    # Retain the enqueue epoch even while an earlier call is in
                    # flight; a later takeover must invalidate queued actions.
                    if name in BY_NAME:
                        q["_session"] = sid
                    if sid:
                        if sid not in lanes:
                            lanes[sid] = ThreadPoolExecutor(max_workers=1)
                            receipts[sid] = ThreadPoolExecutor(max_workers=1)
                            controls[sid] = ThreadPoolExecutor(max_workers=1)
                        receipts[sid].submit(prepare, q, lanes[sid])
                        continue
                except Exception as e:
                    q["_enqueue_error"] = str(e)
            lane.submit(dispatch, q)
    finally:
        with lock:
            closed = True
            affected = set(active.values()) - {None}
        for sid in affected:
            controls[sid].submit(revoke, sid)
        # Finish receipt submissions before closing action executors. Revocation
        # already runs independently for every affected session during this wait.
        for receipt in receipts.values():
            receipt.shutdown(wait=True)
        for lane in [general, *lanes.values(), *controls.values()]:
            lane.shutdown(wait=True)
