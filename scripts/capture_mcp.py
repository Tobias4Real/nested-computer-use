#!/usr/bin/python3
"""Capture a stdio MCP server's actual schemas and read-only representative results.
Example: capture_mcp.py --out baseline/installed --app Blender -- /path/to/server mcp
"""

import argparse, base64, json, selectors, subprocess, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--out", type=Path, required=True)
p.add_argument("--app")
p.add_argument("command", nargs=argparse.REMAINDER)
a = p.parse_args()
command = a.command[1:] if a.command[:1] == ["--"] else a.command
if not command:
    p.error("Server command required")
a.out.mkdir(parents=True, exist_ok=True)
with open(a.out / "stderr.log", "w") as log:
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
        bufsize=1,
    )
    seq = 0

    def rpc(method, params):
        global seq
        seq += 1
        proc.stdin.write(
            json.dumps(dict(jsonrpc="2.0", id=seq, method=method, params=params)) + "\n"
        )
        proc.stdin.flush()
        import select

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if not select.select(
                [proc.stdout], [], [], max(0, deadline - time.monotonic())
            )[0]:
                break
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("Server exited")
            r = json.loads(line)
            if r.get("id") == seq:
                return r
        raise TimeoutError(method)

    def save(name, r):
        # Keep wire JSON verbatim, including image content; write viewable images too.
        (a.out / f"{name}.json").write_text(json.dumps(r, indent=2) + "\n")
        for i, b in enumerate(r.get("result", {}).get("content", [])):
            if b.get("type") == "image":
                (a.out / f"{name}-{i}.png").write_bytes(base64.b64decode(b["data"]))

    try:
        save(
            "initialize",
            rpc(
                "initialize",
                dict(
                    protocolVersion="2025-06-18",
                    capabilities={},
                    clientInfo=dict(name="schema-baseline", version="1"),
                ),
            ),
        )
        proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.flush()
        save("tools", rpc("tools/list", {}))
        save("list_apps", rpc("tools/call", dict(name="list_apps", arguments={})))
        if a.app:
            save(
                "get_app_state",
                rpc(
                    "tools/call", dict(name="get_app_state", arguments=dict(app=a.app))
                ),
            )
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
