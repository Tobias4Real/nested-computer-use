"""Read-only web manager integration against a disposable broker and desktops."""
import argparse
import http.client
import json
import os
from pathlib import Path
import select
import shutil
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


def decode(stream, expected, count=1, codec=None, initial=None):
    codec = codec or preferred
    assert stream.getheader("X-NCU-Codec") == codec, stream.getheaders()
    assert stream.getheader("X-NCU-Backend") == expected_backend, stream.getheaders()
    assert stream.getheader("X-NCU-FPS") == str(fps), stream.getheaders()
    packets = []
    for index in range(count):
        dims, reset, data = initial if index == 0 and initial else frame(stream)
        assert dims == expected and reset == (index == 0), (dims, reset)
        packets.append(data)
    demuxer = "obu" if codec == "av1" else "h264"
    if options.vulkan and count > gop:
        # Decode headers independently at the two-second keyframe boundary.
        # WebCodecs needs explicit H.264 reorder limits to avoid IDR stalls.
        fields = {b"seq_level_idx": 9 if fps > 30 else 8} if codec == "av1" else {
            b"max_num_reorder_frames": 0, b"max_dec_frame_buffering": 1,
            b"log2_max_frame_num_minus4": 3 if gop > 64 else 2,
            b"level_idc": 42 if fps > 30 else 40,
        }
        for keyframe in (packets[0], packets[gop]):
            trace = subprocess.run(
                ["ffmpeg", "-v", "info", "-f", demuxer, "-i", "pipe:0", "-c:v", "copy",
                 "-bsf:v", "trace_headers", "-f", "null", "-"],
                input=keyframe, stderr=subprocess.PIPE, timeout=8, check=True,
            ).stderr.splitlines()
            for field, value in fields.items():
                assert any(field in line and line.endswith(f"= {value}".encode()) for line in trace), field
    command = ["ffmpeg", "-v", "error", "-xerror", "-f", demuxer, "-i", "pipe:0"]
    if options.vulkan and count > 1:
        # Decode through the next keyframe. Sample the animated fixture after
        # resize/padding and allow the narrow white bar to cover one sample.
        command.extend(["-vf", f"select=eq(n\\,{count-1}),scale=16:16", "-pix_fmt", "rgb24",
                        "-f", "rawvideo", "-"])
    else:
        command.extend(["-f", "null", "-"])
    pixels = subprocess.check_output(command, input=b"".join(packets), timeout=12)
    if options.vulkan and count > 1:
        assert len(pixels) == 16*16*3, len(pixels)
        for x, y, color in [(3, 5, (255,0,0)), (11, 5, (0,255,0)),
                            (3, 12, (0,0,255)), (11, 12, (255,255,0))]:
            offset = 3*(16*y+x)
            samples = [pixels[offset+i:offset+i+3] for i in (0, 3, 6)]
            assert any(max(abs(a-b) for a,b in zip(sample,color)) < 45
                       for sample in samples), (codec, color, samples)


def check_idle(stream, session_id):
    # The compositor can report initial damage just after the full capture.
    dims, reset, _ = frame(stream)
    assert dims == (900, 600) and reset
    start = time.monotonic()
    for _ in range(10):
        dims, reset, key = frame(stream)
        assert dims == (900, 600) and not reset
        # At low rates the first delayed frame may still be initial damage.
        # Include time spent waiting in select when timing the next packet.
        received = time.monotonic()
        if received - start > .2:
            if not select.select([stream], [], [], max(.5, 1 / fps + .2))[0]:
                break
            assert fps <= 5, "Repeated idle refresh"
        start = received
    else:
        raise AssertionError("Desktop did not settle")
    demuxer = "obu" if preferred == "av1" else "h264"
    command = ["ffmpeg", "-hide_banner", "-xerror", "-f", demuxer, "-i", "pipe:0"]
    trace = subprocess.run(
        [*command, "-c:v", "copy", "-bsf:v", "trace_headers", "-f", "null", "-"],
        input=key, stderr=subprocess.PIPE, timeout=8, check=True,
    ).stderr.splitlines()

    def field(name):
        return int(next(line for line in trace if name in line).split()[-1])

    if preferred == "av1":
        assert field(b"base_q_idx") == 30
    else:
        assert 26 + field(b"pic_init_qp_minus26") + field(b"slice_qp_delta") == 10

    # Decode resumed motion using only the refinement as the initial reference.
    call("launch_app", session_id=session_id,
         argv=["/usr/bin/python3", str(ROOT / "tests/preview_fixture.py")])
    packets = [key]
    for _ in range(5):
        dims, reset, data = frame(stream)
        assert dims == (900, 600) and not reset
        packets.append(data)
    subprocess.run([*command, "-v", "error", "-f", "null", "-"],
                   input=b"".join(packets), timeout=8, check=True)


parser = argparse.ArgumentParser()
backend = parser.add_mutually_exclusive_group()
backend.add_argument("--vaapi", action="store_true", help="Exercise FFmpeg VA-API encoders")
backend.add_argument("--vulkan", action="store_true", help="Require direct Vulkan Video")
parser.add_argument("--codec", choices=["auto", "av1", "h264"], default="auto")
parser.add_argument("--fps", type=int, choices=range(1, 61), metavar="FPS")
options = parser.parse_args()
fps = options.fps or 30
gop = 2 * fps
expected_backend = "vulkan" if options.vulkan else "vaapi" if options.vaapi else "software"
preferred = "h264" if options.codec == "h264" else "av1"
with tempfile.TemporaryDirectory(prefix="ncu-web-") as directory:
    os.environ.update(NCU_STATE_DIR=directory + "/state", NCU_BROKER_DIR=directory + "/broker")
    ids = []
    server = None
    try:
        command = [str(ROOT / "ncu"), "web", "--listen"]
        denied = subprocess.run([*command, "0.0.0.0:0"], timeout=8, capture_output=True)
        assert denied.returncode and b"loopback" in denied.stderr
        for invalid in ("0", "61", "1.5"):
            denied = subprocess.run([*command, "127.0.0.1:0", "--fps", invalid], timeout=8, capture_output=True)
            assert denied.returncode and b"--fps" in denied.stderr
        flags = ["--" + expected_backend]
        if options.fps:
            flags.extend(["--fps", str(fps)])
        if options.codec != "auto":
            flags.extend(["--codec", options.codec])
        # Only the test server sees the temporary encoder override below.
        env = os.environ | {"PATH": directory + os.pathsep + os.environ["PATH"]}
        if options.vulkan:
            override = Path(directory) / "ffmpeg"
            override.write_text('#!/bin/sh\ntouch "$(dirname "$0")/ffmpeg-called"\nexit 1\n')
            override.chmod(0o700)
        server = subprocess.Popen([*command, "127.0.0.1:0", *flags],
                                  stdout=subprocess.PIPE, text=True, env=env)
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
        incompatible = {"auto": "unknown", "av1": "h264", "h264": "av1"}[options.codec]
        get("/stream/" + first, 406, **{"X-NCU-Codecs": incompatible}).close()
        with get("/stream/" + first, **{"X-NCU-Codecs": "h264, av1"}) as stream:
            decode(stream, (800, 600), count=gop + 5 if options.vulkan else 5)
            get("/stream/" + first, 409).close()
            after = call("get_session", session_id=first)
            for key in ["attention", "epoch", "mode", "held_input"]:
                assert before[key] == after[key], key
            request(Path(before["manifest"]), dict(op="resize", width=803, height=603, scale=1))
            # Drain frames queued while FFmpeg checked the preceding GOP.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                dims, reset, data = frame(stream)
                if dims == (803, 603):
                    assert reset
                    if options.vulkan:
                        # Both new slots must feed one continuous decoder after
                        # the reset. A stale allocation or extra reset breaks it.
                        decode(stream, dims, count=6, initial=(dims, reset, data))
                    break
            else:
                raise AssertionError("Stream did not follow resize")
        with get("/stream/" + second) as stream:
            decode(stream, (900, 600))
        with get("/stream/" + first) as stream:
            decode(stream, (803, 603))
        # Idle disconnect must free the slot without waiting for desktop damage.
        with get("/stream/" + second) as stream:
            if options.vulkan:
                check_idle(stream, second)
            else:
                decode(stream, (900, 600))
        if options.codec == "auto":
            with get("/stream/" + first, **{"X-NCU-Codecs": "h264"}) as stream:
                decode(stream, (803, 603), count=gop + 5 if options.vulkan else 5, codec="h264")
        if options.codec == "auto" and not options.vulkan:
            # Make AV1 initialization fail on an idle desktop. The same first
            # frame must reach the real H.264 encoder on the selected backend.
            override = Path(directory) / "ffmpeg"
            h264 = "h264_vaapi" if options.vaapi else "libx264"
            override.write_text(f"""#!/usr/bin/python3
import os, sys
encoder = sys.argv[sys.argv.index("-c:v") + 1]
if encoder != {h264!r}:
    sys.exit(1)
os.execv({shutil.which("ffmpeg")!r}, sys.argv)
""")
            override.chmod(0o700)
            with get("/stream/" + second) as stream:
                decode(stream, (900, 600), codec="h264")
            get("/stream/" + first, 503, **{"X-NCU-Codecs": "av1"}).close()
        call("stop_session", session_id=second)
        get("/stream/" + second, 404).close()
        assert [row["id"] for row in json.load(get("/sessions"))] == [first]
        assert not (Path(directory) / "ffmpeg-called").exists()
        print(f"PASS: {options.codec} streaming at {fps} FPS target, codec negotiation, contention, ownership, resize, switching and stop")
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
