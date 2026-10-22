"""Restore minimized windows through the desktop menu inside an isolated test host."""

import os, subprocess, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request, read_session

sessions = []
client = None
out = ROOT / "build/validation"
out.mkdir(parents=True, exist_ok=True)


def start(env=None, backend="headless"):
    session = Path(subprocess.check_output(
        [str(ROOT / "ncu"), "start", "--backend", backend], env=env, text=True
    ).strip())
    sessions.append(session)
    return session


def wait(predicate, description):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Timed out: " + description)


def windows(session):
    return request(session, dict(op="status"))["windows"]


def call(name, **args):
    result = client.call(name, dict(app="labwc", **args))
    assert not result.get("isError"), result
    return result


try:
    host = start()
    env = os.environ.copy()
    env.update(
        WAYLAND_DISPLAY=read_session(host)["wayland_socket"],
        XDG_RUNTIME_DIR=read_session(host)["runtime"],
    )
    child = start(env, "wayland")
    wait(lambda: windows(host), "nested compositor window")
    request(host, dict(op="window", app="labwc", action="maximize"))
    for name in ("menu-first", "menu-second"):
        request(child, dict(op="launch", command=[
            "/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py"), name
        ]))
    wait(lambda: len(windows(child)) == 2, "both application windows")
    for window in windows(child):
        request(child, dict(op="window", app=window["window_id"], action="minimize"))
    wait(lambda: all(w["minimized"] for w in windows(child)), "both windows minimized")
    request(child, dict(op="mode", mode="manual"))

    # Agent input in the isolated host acts as manual input to the child.
    # Observations target the host's compositor window so they cannot restore
    # a child application themselves and mask a broken menu.
    client = Client(host)
    call("get_app_state")
    call("click", x=400, y=300, mouse_button="right")
    call("press_key", key="Down")
    call("press_key", key="Right")
    result = client.call("get_app_state", dict(app="labwc"),
                         image=str(out / "windows-menu.png"))
    assert not result.get("isError"), result
    assert all(w["minimized"] for w in windows(child))
    call("press_key", key="Return")
    restored = wait(
        lambda: [w for w in windows(child) if not w["minimized"] and w["active"]],
        "menu selection restores and focuses a minimized window",
    )
    assert len(restored) == 1
    assert sum(w["minimized"] for w in windows(child)) == 1
    print("PASS: Windows submenu restored", restored[0]["title"])
finally:
    try:
        if client:
            client.close()
    finally:
        for session in reversed(sessions):
            subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(session)], check=True)
