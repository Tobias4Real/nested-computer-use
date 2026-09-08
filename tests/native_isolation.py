"""A headless test host contains a native nested labwc. Never inject into the real host."""

import json, os, sys, subprocess, time, concurrent.futures
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request, read_session

sessions = []
report = []


def start(env=None, backend="headless", width=1440, height=1000):
    s = Path(
        subprocess.check_output(
            [
                str(ROOT / "ncu"),
                "start",
                "--backend",
                backend,
                "--width",
                str(width),
                "--height",
                str(height),
            ],
            env=env,
            text=True,
        ).strip()
    )
    sessions.append(s)
    return s


def launch(s, name):
    return request(
        s,
        dict(
            op="launch",
            command=["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py"), name],
        ),
    )


def waitapp(s, app):
    for _ in range(100):
        if any(w["app_id"] == app for w in request(s, dict(op="status"))["windows"]):
            return
        time.sleep(0.05)
    raise AssertionError("App startup timeout " + app)


def call(c, name, **a):
    r = c.call(name, a)
    if r.get("isError"):
        raise AssertionError(r)
    return r


def state(s, name):
    return json.loads((s.parent / f"{name}.json").read_text())


def passed(s):
    report.append(s)
    print("PASS:", s, flush=True)


try:
    host = start()
    launch(host, "host-sentinel")
    waitapp(host, "host-sentinel")
    hc = Client(host)
    call(hc, "get_app_state", app="host-sentinel")
    host_before = state(host, "host-sentinel")
    env = os.environ.copy()
    env.update(
        WAYLAND_DISPLAY=read_session(host)["wayland_socket"],
        XDG_RUNTIME_DIR=read_session(host)["runtime"],
    )
    child = start(env, backend="wayland", width=1280, height=800)
    launch(child, "nested-target")
    waitapp(child, "nested-target")
    waitapp(host, "labwc")
    cc = Client(child)
    call(hc, "get_app_state", app="labwc")
    r = call(cc, "get_app_state", app="nested-target")
    assert r["structuredContent"]["screenshot"]["width"] == 1280
    passed("Native nested screenshot works under an independently rendering test host")
    # Type directly into the child, then forward host inputs into its nested surface.
    call(cc, "click", app="nested-target", x=150, y=78)
    call(cc, "type_text", app="nested-target", text="agent text")
    child_before = state(child, "nested-target")
    call(hc, "press_key", app="labwc", key="a")
    call(hc, "click", app="labwc", x=200, y=80)
    child_after = state(child, "nested-target")
    assert (
        child_after["entry"] == child_before["entry"]
        and child_after["clicks"] == child_before["clicks"]
    )
    assert (
        state(host, "host-sentinel")["entry"] == host_before["entry"]
        and state(host, "host-sentinel")["text"] == host_before["text"]
    )
    passed(
        "Agent mode ignores backend-forwarded host keyboard/pointer; child actions leave test-host app unchanged"
    )
    # F12 is a physical event only in the child; it is a virtual key in the test host.
    call(hc, "press_key", app="labwc", key="F12")
    assert request(child, dict(op="status"))["mode"] == "manual"
    r = cc.call("type_text", dict(app="nested-target", text="rejected"))
    assert r.get("isError")
    call(hc, "press_key", app="labwc", key="b")
    assert state(child, "nested-target")["entry"] != child_before["entry"]
    call(hc, "press_key", app="labwc", key="F12")
    assert request(child, dict(op="status"))["mode"] == "agent"
    passed(
        "Physical F12 takeover/resume; manual mode accepts forwarded input and rejects MCP actions"
    )
    # Privileged globals must be absent on the public child socket.
    info = subprocess.check_output(
        ["wayland-info"],
        env=dict(os.environ, WAYLAND_DISPLAY=read_session(child)["wayland_socket"]),
        text=True,
    )
    for p in (
        "ncu_control_v1",
        "zwlr_virtual_pointer_manager_v1",
        "zwp_virtual_keyboard_manager_v1",
        "zwlr_screencopy_manager_v1",
    ):
        assert p not in info, p
    passed("Unprivileged clients cannot bind control, virtual input or capture globals")
    request(host, dict(op="window", app="host-sentinel", action="activate"))
    time.sleep(0.2)
    r = cc.call("get_app_state", dict(app="nested-target"))
    assert r.get("isError") and "capture" in r["content"][0]["text"]
    request(host, dict(op="window", app="labwc", action="activate"))
    time.sleep(0.2)
    call(cc, "get_app_state", app="nested-target")
    passed("Fully obscured native output throttles and recovers when uncovered")
    # Actual native output throttles when its only host window is minimized.
    request(host, dict(op="window", app="labwc", action="minimize"))
    time.sleep(0.15)
    r = cc.call("get_app_state", dict(app="nested-target"))
    assert r.get("isError") and "capture" in r["content"][0]["text"], r
    passed(
        "Minimized native preview exhibits frame throttling; capture fails explicitly"
    )
    request(host, dict(op="window", app="labwc", action="activate"))
    time.sleep(0.2)
    call(cc, "get_app_state", app="nested-target")
    passed("Native capture recovers after the test host restores its window")
    # Killing the persistent bridge must force manual mode and release input in the compositor.
    # Observe through physical F12 toggle: disconnected owner can never reacquire agent mode.
    os.kill(read_session(child)["helper_pid"], 9)
    time.sleep(0.1)
    call(hc, "press_key", app="labwc", key="c")
    assert "c" in state(child, "nested-target")["entry"]
    call(hc, "press_key", app="labwc", key="F12")
    call(hc, "press_key", app="labwc", key="d")
    assert "d" in state(child, "nested-target")["entry"]
    r = cc.call("press_key", dict(app="nested-target", key="x"))
    assert r.get("isError")
    passed(
        "Bridge death forces manual input and cannot silently reacquire agent ownership"
    )
    cc.close()
    hc.close()
finally:
    for s in reversed(sessions):
        try:
            subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(s)], check=True)
        except Exception:
            pass
    (ROOT / "build/validation/native-tests.json").write_text(
        json.dumps(report, indent=2)
    )
