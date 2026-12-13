"""Concurrent stdio MCP adapter with explicit session routing and revocation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import sys
import threading
from schemas import TOOLS, MANAGED_TOOLS, BY_NAME, MANAGED_BY_NAME, validate


class SessionQueue:
    """Independent FIFO workers for ordered receipt, dispatch and revocation."""

    def __init__(self, sid):
        self.sid = sid
        self.receipts = ThreadPoolExecutor(max_workers=1)
        self.actions = ThreadPoolExecutor(max_workers=1)
        self.controls = ThreadPoolExecutor(max_workers=1)
        self.pending = 0

    def shutdown(self, wait):
        # Receipts hand work to actions. Drain in that order on EOF.
        self.receipts.shutdown(wait=wait)
        self.actions.shutdown(wait=wait)
        self.controls.shutdown(wait=wait)


@dataclass
class Call:
    queue: SessionQueue | None = None
    desktop: bool = False
    active: bool = False
    cancelled: bool = False
    epoch: int | None = None
    error: str | None = None


def stdio(path=None):
    from session import read_session, request
    from broker import broker_request
    fixed = path is not None
    if fixed:
        read_session(path)
    else:
        broker_request(dict(op="ping"))
    lock = threading.RLock()
    output = threading.Lock()
    closed = False
    pending = {}
    queues = {}
    general = ThreadPoolExecutor(max_workers=8)

    def route(sid, payload):
        return request(path, payload) if fixed else broker_request(dict(op="route", session_id=sid, payload=payload))

    def send(value):
        with output:
            print(json.dumps(value), flush=True)

    def release(queue):
        # Called under lock. A control RPC can outlast the action it revoked.
        queue.pending -= 1
        if not queue.pending and not closed:
            del queues[queue.sid]
            queue.shutdown(wait=False)

    def revoke(queue):
        try:
            route(queue.sid, dict(op="mode", mode="manual"))
        except Exception:
            pass
        finally:
            with lock:
                release(queue)

    def cancel(call):
        if not call.cancelled and call.active and call.desktop:
            call.queue.pending += 1
            call.queue.controls.submit(revoke, call.queue)
        call.cancelled = True

    def invoke(ident, params, call):
        try:
            with lock:
                if closed or call.cancelled:
                    raise RuntimeError("MCP request cancelled/disconnected before dispatch")
                call.active = call.error is None
            try:
                if call.error is not None:
                    raise ValueError(call.error)
                payload = dict(op="call", name=params["name"], arguments=params.get("arguments", {}),
                               expected_epoch=call.epoch)
                return request(path, payload) if fixed else broker_request(payload)
            except Exception as e:
                return dict(isError=True, content=[dict(type="text", text=str(e))])
        finally:
            # Forget the request before publishing its reply. The client can
            # immediately reuse its ID, including after cancellation.
            with lock:
                del pending[ident]

    def dispatch(q, call=None):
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
                r = invoke(ident, params, call)
            else:
                send(dict(jsonrpc="2.0", id=ident, error=dict(code=-32601, message="Method not found")))
                return
            send(dict(jsonrpc="2.0", id=ident, result=r))
        except Exception as e:
            send(dict(jsonrpc="2.0", id=ident, error=dict(code=-32603, message=str(e))))
        finally:
            if call and call.queue:
                with lock:
                    release(call.queue)

    def prepare(q, call):
        # Capture the epoch even while an earlier action is still running.
        try:
            with lock:
                if closed or call.cancelled:
                    raise RuntimeError("MCP request cancelled/disconnected before receipt")
            if call.desktop:
                call.epoch = route(call.queue.sid, dict(op="status"))["epoch"]
        except Exception as e:
            call.error = str(e)
        call.queue.actions.submit(dispatch, q, call)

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
                    if type(ident) in (int, str) and ident in pending:
                        cancel(pending[ident])
                continue
            ident = q.get("id")
            if ident is None:
                continue
            if type(ident) not in (int, str):
                send(dict(jsonrpc="2.0", id=None, error=dict(code=-32600, message="Invalid request ID")))
                continue
            if q["method"] != "tools/call":
                general.submit(dispatch, q)
                continue
            call = Call()
            sid = None
            try:
                params = q.get("params", {})
                name, args = params["name"], params.get("arguments", {})
                catalog = BY_NAME if fixed else MANAGED_BY_NAME
                validate(catalog[name]["inputSchema"], args)
                sid = str(path) if fixed else args.get("session_id")
                call.desktop = name in BY_NAME
            except Exception as e:
                call.error = str(e)
            with lock:
                if ident in pending:
                    send(dict(jsonrpc="2.0", id=ident, error=dict(code=-32600, message="Duplicate request ID")))
                    continue
                pending[ident] = call
                if sid is None:
                    general.submit(dispatch, q, call)
                else:
                    if sid not in queues:
                        queues[sid] = SessionQueue(sid)
                    call.queue = queues[sid]
                    call.queue.pending += 1
                    call.queue.receipts.submit(prepare, q, call)
    finally:
        with lock:
            closed = True
            for call in pending.values():
                cancel(call)
        # All revocations have been submitted before waiting on any session.
        for queue in queues.values():
            queue.shutdown(wait=True)
        general.shutdown(wait=True)
