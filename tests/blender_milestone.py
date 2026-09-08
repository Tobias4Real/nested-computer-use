"""Run against Blender launched with blender_fixture.py. All UI actions use MCP."""

import json, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

session = Path(sys.argv[1])
runtime = session.parent
out = ROOT / "build/validation"
out.mkdir(exist_ok=True)
c = Client(session)
report = []


def state():
    return json.loads((runtime / "blender-state.json").read_text())


def call(name, **args):
    r = c.call(
        name, dict(app="blender", **args), image=out / f"{len(report):02}-{name}.png"
    )
    if r.get("isError"):
        raise AssertionError(r)
    report.append(dict(tool=name, args=args, metadata=r.get("structuredContent")))
    (out / "mcp-results.json").write_text(json.dumps(report, indent=2))
    return r


call("get_app_state")
call("click", x=530, y=385)
before = state()
call("drag", from_x=500, from_y=350, to_x=680, to_y=410, mouse_button="middle")
after = state()
assert (
    before["views"][0]["rotation"] != after["views"][0]["rotation"]
), "MMB orbit did not reach Blender"
before = state()
call(
    "drag",
    from_x=500,
    from_y=350,
    to_x=560,
    to_y=400,
    mouse_button="middle",
    modifiers=["shift"],
)
after = state()
assert (
    before["views"][0]["location"] != after["views"][0]["location"]
), "Shift+MMB pan failed"
before = state()
call(
    "drag",
    from_x=500,
    from_y=350,
    to_x=500,
    to_y=430,
    mouse_button="middle",
    modifiers=["ctrl"],
)
after = state()
assert (
    before["views"][0]["distance"] != after["views"][0]["distance"]
), "Ctrl+MMB zoom failed"
call("press_key", key="F2")
call("type_text", text="MCP Cube ä")
call("press_key", key="Return")
assert "MCP Cube ä" in state()["objects"], "Unicode rename failed"
before = state()
call("scroll", x=500, y=350, direction="up", pages=1)
after = state()
assert (
    before["views"][0]["distance"] != after["views"][0]["distance"]
), "Coordinate scroll failed"
(out / "blender-state.json").write_text(json.dumps(state(), indent=2))
c.close()
print(
    "PASS: MCP screenshots, click, MMB orbit, Shift+MMB pan, Ctrl+MMB zoom, Unicode typing, key chord, scrolling"
)
