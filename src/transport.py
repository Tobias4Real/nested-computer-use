"""One newline-delimited JSON exchange per same-UID Unix socket connection."""
import json
import os
import select
import socket
import socketserver
import struct
import threading

MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_REPLY_BYTES = 32 * 1024 * 1024
TOOL_CALL_TIMEOUT_SEC = 140


def exchange(endpoint, payload, timeout, service):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(endpoint))
        sock.sendall((json.dumps(payload) + "\n").encode())
        with sock.makefile("rb") as stream:
            line = stream.readline(MAX_REPLY_BYTES)
        if not line:
            raise RuntimeError(f"{service} disconnected")
        return json.loads(line)


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class Handler(socketserver.StreamRequestHandler):
    """Subclasses supply dispatch, wire errors and optional disconnect revocation."""

    def handle(self):
        credentials = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack("3i", credentials)[1] != os.getuid():
            return
        finished = threading.Event()
        try:
            q = json.loads(self.rfile.readline(MAX_REQUEST_BYTES))
            revoke = self.on_disconnect(q)
            if revoke is not None:
                threading.Thread(target=self.watch_disconnect, args=(finished, revoke),
                                 daemon=True).start()
            response = self.dispatch(q)
        except Exception as exc:
            response = self.error(exc)
        finally:
            finished.set()
        try:
            self.wfile.write((json.dumps(response) + "\n").encode())
        except (BrokenPipeError, ConnectionResetError):
            pass

    def watch_disconnect(self, finished, revoke):
        while not finished.wait(.05):
            try:
                if select.select([self.request], [], [], 0)[0] and not self.request.recv(1, socket.MSG_PEEK):
                    if not finished.is_set():
                        revoke()
                    return
            except (OSError, RuntimeError, ValueError):
                return
