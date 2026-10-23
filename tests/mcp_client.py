import json, subprocess, base64
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Client:
    def __init__(self, session=None):
        self.process = subprocess.Popen(
            [str(ROOT / "ncu"), "mcp"] + (["--session", str(session)] if session else []),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.seq = 0
        self.request(
            "initialize",
            dict(
                protocolVersion="2025-06-18",
                capabilities={},
                clientInfo=dict(name="ncu-validation", version="1"),
            ),
        )

    def request(self, method, params):
        self.seq += 1
        self.process.stdin.write(
            json.dumps(dict(jsonrpc="2.0", id=self.seq, method=method, params=params))
            + "\n"
        )
        self.process.stdin.flush()
        r = json.loads(self.process.stdout.readline())
        if "error" in r:
            raise RuntimeError(r["error"])
        return r["result"]

    def call(self, name, args=None, image=None):
        r = self.request("tools/call", dict(name=name, arguments=args or {}))
        if image:
            for b in r.get("content", []):
                if b["type"] == "image":
                    Path(image).write_bytes(base64.b64decode(b["data"]))
        return r

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=2)
