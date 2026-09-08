"""MCP EOF/cancel/queued-request behavior on a live test session."""

import json, sys, time, select
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request

s = Path(sys.argv[1])
reports = []
for method in ("eof", "cancel", "queued"):
    request(s, dict(op="mode", mode="agent"))
    c = Client(s)
    assert not c.call("get_app_state", dict(app="ncu-fixture")).get("isError")
    ident = c.seq + 1

    def write(q):
        c.process.stdin.write(json.dumps(q) + "\n")
        c.process.stdin.flush()

    write(
        dict(
            jsonrpc="2.0",
            id=ident,
            method="tools/call",
            params=dict(
                name="drag",
                arguments=dict(
                    app="ncu-fixture",
                    from_x=300,
                    from_y=300,
                    to_x=600,
                    to_y=400,
                    mouse_button="middle",
                    modifiers=["shift"],
                    duration_ms=4000,
                ),
            ),
        )
    )
    for _ in range(100):
        if request(s, dict(op="status"))["held_input"]["buttons"]:
            break
        time.sleep(0.03)
    else:
        raise AssertionError("Drag did not start")
    if method == "eof":
        c.process.stdin.close()
    elif method == "cancel":
        write(
            dict(
                jsonrpc="2.0",
                method="notifications/cancelled",
                params=dict(requestId=ident, reason="test"),
            )
        )
    else:
        write(
            dict(
                jsonrpc="2.0",
                id=ident + 1,
                method="tools/call",
                params=dict(
                    name="type_text",
                    arguments=dict(app="ncu-fixture", text="QUEUED_MCP_MUST_NOT_TYPE"),
                ),
            )
        )
        time.sleep(0.1)
        request(s, dict(op="mode", mode="manual"))
        request(s, dict(op="mode", mode="agent"))
    assert select.select([c.process.stdout], [], [], 5)[0], method
    r = json.loads(c.process.stdout.readline())
    assert r.get("error") or r["result"].get("isError"), r
    if method == "queued":
        assert select.select([c.process.stdout], [], [], 5)[0]
        r = json.loads(c.process.stdout.readline())
        assert r.get("error") or r["result"].get("isError"), r
        state = json.loads((s.parent / "ncu-fixture.json").read_text())
        assert "QUEUED_MCP_MUST_NOT_TYPE" not in state["text"]
    else:
        assert request(s, dict(op="status"))["mode"] == "manual"
    if method == "eof":
        c.process.wait(timeout=3)
    else:
        c.close()
    reports.append(method + ": active or queued MCP action revoked")
    print("PASS:", reports[-1], flush=True)
request(s, dict(op="mode", mode="agent"))
(ROOT / "build/validation/mcp-lifecycle.json").write_text(json.dumps(reports, indent=2))
