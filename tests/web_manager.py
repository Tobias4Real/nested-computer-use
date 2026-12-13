"""Read-only web manager integration against a disposable broker and desktops."""
import argparse
import http.client
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from mcp_client import ROOT
sys.path.insert(0, str(ROOT / "src"))
from broker import broker_request, process_matches
from ncu import request, read_session


def call(tool, **args):
    reply = broker_request(dict(op="call", name=tool, arguments=args))
    assert not reply.get("isError"), reply
    return reply["structuredContent"]


def get(path, status=200, **headers):
    client = http.client.HTTPConnection(url.hostname, url.port, timeout=8)
    client.request("GET", path, headers={"Authorization": "Bearer " + url.fragment, **headers})
    response = client.getresponse()
    assert response.status == status, (path, response.status, response.read(256))
    assert response.getheader("Cache-Control") == "no-store"
    return response


def frame(stream):
    size, width, height, reset = struct.unpack("<IHHB", stream.read(9))
    assert 0 < size <= 32 * 1024 * 1024
    data = stream.read(size)
    assert len(data) == size
    return (width, height), reset, data


def decode(stream, expected, count=1):
    packets = []
    for index in range(count):
        dims, reset, data = frame(stream)
        assert dims == expected and reset == (index == 0), (dims, reset)
        packets.append(data)
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "obu", "-i", "pipe:0",
                    "-f", "null", "-"], input=b"".join(packets), timeout=8, check=True)


parser = argparse.ArgumentParser()
parser.add_argument("--vaapi", action="store_true", help="Exercise hardware AV1 instead of libaom")
options = parser.parse_args()
with tempfile.TemporaryDirectory(prefix="ncu-web-") as directory:
    os.environ.update(NCU_STATE_DIR=directory + "/state", NCU_BROKER_DIR=directory + "/broker")
    ids = []
    server = None
    try:
        command = [str(ROOT / "ncu"), "web", "--listen"]
        denied = subprocess.run([*command, "0.0.0.0:0"], timeout=8, capture_output=True)
        assert denied.returncode and b"loopback" in denied.stderr
        server = subprocess.Popen([*command, "127.0.0.1:0", *([] if options.vaapi else ["--software"])],
                                  stdout=subprocess.PIPE, text=True)
        assert select.select([server.stdout], [], [], 8)[0]
        url = urlsplit(server.stdout.readline().strip())
        assert url.hostname == "127.0.0.1" and len(url.fragment) == 64
        assert url.fragment not in get("/").read().decode()
        get("/sessions", 401, Authorization="").close()
        get("/sessions", 403, Origin="http://example.org").close()
        get("/sessions", 403, Host="example.org").close()
        get("/stream/../../session.json", 404).close()
        assert json.load(get("/sessions")) == []
        for i in range(2):
            session = call("create_session", name=f"Desktop {i}", request_id=str(i),
                           width=800 + 100*i, height=600)
            ids.append(session["session_id"])
        first, second = ids
        call("request_help", session_id=first, message="Review")
        before = call("get_session", session_id=first)
        rows = json.load(get("/sessions"))
        assert [row["id"] for row in rows] == ids and rows[0]["attention"] == "Review"
        assert not any("manifest" in row or "request_id" in row for row in rows)
        get("/stream/" + first, 401, Authorization="Bearer invalid").close()
        call("launch_app", session_id=first, argv=["/usr/bin/python3", str(ROOT / "tests/preview_fixture.py")])
        with get("/stream/" + first) as stream:
            decode(stream, (800, 600), count=5)
            get("/stream/" + first, 409).close()
            after = call("get_session", session_id=first)
            for key in ["attention", "epoch", "mode", "held_input"]:
                assert before[key] == after[key], key
            request(Path(before["manifest"]), dict(op="resize", width=803, height=603, scale=1))
            for _ in range(12):
                dims, reset, _ = frame(stream)
                if dims == (803, 603):
                    assert reset
                    break
            else:
                raise AssertionError("Stream did not follow resize")
        with get("/stream/" + second) as stream:
            decode(stream, (900, 600))
        with get("/stream/" + first) as stream:
            decode(stream, (803, 603))
        # Idle disconnect must free the slot without waiting for desktop damage.
        with get("/stream/" + second) as stream:
            decode(stream, (900, 600))
        call("stop_session", session_id=second)
        get("/stream/" + second, 404).close()
        assert [row["id"] for row in json.load(get("/sessions"))] == [first]
        print("PASS: authenticated AV1 streaming, contention, ownership, resize, switching and stop")
    finally:
        if server and server.poll() is None:
            server.terminate()
            server.wait(timeout=5)
        try:
            for sid in ids:
                path = Path(call("stop_session", session_id=sid)["manifest"])
                supervisor = read_session(path)["supervisor_pid"]
                deadline = time.monotonic() + 5
                while process_matches(supervisor, path.parent) and time.monotonic() < deadline:
                    time.sleep(.04)
                call("cleanup_session", session_id=sid)
        finally:
            os.kill(broker_request(dict(op="ping"))["pid"], signal.SIGTERM)
