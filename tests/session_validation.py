"""Ownership, resizing, switching and AT-SPI integration checks through MCP."""

import concurrent.futures, json, os, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request

session = Path(sys.argv[1])
runtime = session.parent
c = Client(session)
report = []


def call(name, **args):
    r = c.call(name, args)
    if r.get("isError"):
        raise AssertionError(r)
    return r


def fixture():
    return json.loads((runtime / "ncu-fixture.json").read_text())


def snap():
    return call("get_app_state", app="ncu-fixture", text_limit=20000)[
        "structuredContent"
    ]


def element(m, needle):
    return next(
        line.strip().split()[0]
        for line in m["accessibility"]["tree"].splitlines()
        if needle in line
    )


def passed(s):
    report.append(s)
    print("PASS:", s, flush=True)


m = snap()
before = fixture()["clicks"]
ref = element(m, "button 'Increment'")
call("click", app="ncu-fixture", element_index=ref)
assert fixture()["clicks"] == before + 1
bad = c.call("click", dict(app="ncu-fixture", element_index=ref))
assert bad.get("isError")
passed("AT-SPI click and stale reference rejection")
m = snap()
entry = element(m, "text ''")
call("set_value", app="ncu-fixture", element_index=entry, value="semantic value ä")
assert fixture()["entry"] == "semantic value ä"
m = snap()
entry = element(m, "text ''")
call("select_text", app="ncu-fixture", element_index=entry, start=0, end=8)
assert fixture()["selection"] == [0, 8]
passed("AT-SPI text setting and text selection")
m = snap()
pane = element(m, "scroll pane")
r = c.call("scroll", dict(app="ncu-fixture", element_index=pane, direction="down"))
# This toolkit may expose Component without implementing scrollTo: must explicitly say unsupported.
assert not r.get("isError") or "Unsupported" in r["content"][0]["text"]
passed("AT-SPI scrolling returns implementation result or explicit unsupported")
call("get_app_state", app="blender")
assert next(
    w
    for w in request(session, dict(op="status"))["windows"]
    if w["app_id"] == "blender"
)["active"]
snap()
assert next(
    w
    for w in request(session, dict(op="status"))["windows"]
    if w["app_id"] == "ncu-fixture"
)["active"]
passed("Window discovery and switching")
request(session, dict(op="resize", width=1024, height=768, scale=1))
time.sleep(0.15)
r = c.call("click", dict(app="ncu-fixture", x=50, y=50))
assert r.get("isError") and "stale" in r["content"][0]["text"]
m = snap()
assert m["screenshot"]["width"] == 1024 and m["screenshot"]["height"] == 768
call("click", app="ncu-fixture", x=100, y=42)
request(session, dict(op="resize", width=1280, height=800, scale=2))
time.sleep(0.15)
m = snap()
assert m["screenshot"]["scale"] == 2
before = fixture()["clicks"]
call("click", app="ncu-fixture", x=200, y=82)
assert fixture()["clicks"] == before + 1
request(session, dict(op="resize", width=1280, height=800, scale=1))
time.sleep(0.15)
snap()
passed("Resize invalidation and scale-2 coordinate mapping")
# Queued request must retain its enqueue epoch, even across manual -> agent.
a = Client(session)
b = Client(session)
with concurrent.futures.ThreadPoolExecutor() as pool:
    drag = pool.submit(
        a.call,
        "drag",
        dict(
            app="ncu-fixture",
            from_x=350,
            from_y=250,
            to_x=650,
            to_y=400,
            mouse_button="middle",
            modifiers=["shift"],
            duration_ms=4000,
        ),
    )
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        st = request(session, dict(op="status"))
        if st["held_input"]["buttons"]:
            break
        time.sleep(0.03)
    assert st["held_input"]["buttons"], st
    queued = pool.submit(
        b.call, "type_text", dict(app="ncu-fixture", text="SHOULD NEVER ARRIVE")
    )
    time.sleep(0.15)
    start = time.monotonic()
    manual = request(session, dict(op="mode", mode="manual"))
    latency = time.monotonic() - start
    assert manual["mode"] == "manual"
    dr = drag.result(timeout=5)
    qr = queued.result(timeout=5)
    assert dr.get("isError") and qr.get("isError"), (dr, qr)
    assert "SHOULD NEVER ARRIVE" not in fixture()["text"]
    r = c.call("press_key", dict(app="ncu-fixture", key="a"))
    assert r.get("isError")
    request(session, dict(op="mode", mode="agent"))
    r = c.call("click", dict(app="ncu-fixture", x=20, y=20))
    assert r.get("isError")
    snap()
    st = request(session, dict(op="status"))
    assert (
        not st["held_input"]["buttons"]
        and not st["held_input"]["keys"]
        and not st["held_input"]["modifiers"]
    )
passed(
    f"Takeover mid-drag ({latency*1000:.0f} ms), held state release, queued action rejection, manual input refusal"
)
a.close()
b.close()
c.close()
(ROOT / "build/validation/session-tests.json").write_text(json.dumps(report, indent=2))
