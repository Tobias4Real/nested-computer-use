"""Exercise the real viewer clipboard buttons in two disposable headless desktops."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import read_session, request


OUT = ROOT / "build/validation/clipboard"
APP = "clipboard-fixture"
VIEWER = "ncu-preview"
SEND = "Send clipboard to session"
GET = "Get clipboard from session"


def wait(check, description):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if value := check():
                return value
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {description}. See {OUT}")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    sessions = []
    viewer = client = None
    stats_path = OUT / "stats.json"
    stats_path.unlink(missing_ok=True)
    trace_path = OUT / "viewer.log"

    def start():
        path = Path(subprocess.check_output([
            str(ROOT / "ncu"), "start", "--backend", "headless",
            "--width", "1280", "--height", "900",
        ], text=True).strip())
        sessions.append(path)
        return path

    def stats():
        return json.loads(stats_path.read_text())

    def buffer(path):
        return json.loads((path.parent / f"{APP}.json").read_text())["text"]

    def call(name, app=VIEWER, **args):
        result = client.call(name, dict(app=app, **args))
        assert not result.get("isError"), result
        return result.get("structuredContent", result)

    def key(key, app=VIEWER):
        call("press_key", app=app, key=key)

    def element(role, name):
        tree = call("get_app_state", text_limit="max")["accessibility"]["tree"]
        return next((line.split()[0] for line in tree.splitlines()
                     if f" {role} '{name}' [" in line), None)

    def action(name):
        call("click", element_index=wait(lambda: element("button", name), name))

    def trace_count(request):
        return len(re.findall(request, trace_path.read_bytes()))

    def host_editor():
        call("get_app_state", app=APP)
        call("click", app=APP, x=200, y=150)
        key("ctrl+a", app=APP)

    def copy_from_host(text):
        host_editor()
        call("type_text", app=APP, text=text)
        wait(lambda: buffer(host) == text, "host editor text")
        key("ctrl+a", app=APP)
        key("ctrl+c", app=APP)
        call("get_app_state")

    def session_editor():
        state = stats()
        ox, oy, width, height = state["view"]
        remote_width, remote_height = state["width"], state["height"]
        scale = min(width / remote_width, height / remote_height)
        call("get_app_state")
        call("click", x=round(ox + (width - remote_width * scale) / 2 + 150 * scale),
             y=round(oy + (height - remote_height * scale) / 2 + 140 * scale))
        key("ctrl+a")

    try:
        host, session = start(), start()
        fixture = ["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py"), APP]
        for path in sessions:
            app = request(path, dict(op="launch", command=fixture))
            wait(lambda: (path.parent / f"{APP}.json").exists(), "clipboard fixture")
        source_pid = app["pid"]

        env = os.environ | read_session(host)["app_env"] | dict(
            NCU_PREVIEW_STATS=str(stats_path), GTK_A11Y="atspi", WAYLAND_DEBUG="client"
        )
        with trace_path.open("w") as log:
            viewer = subprocess.Popen([
                "/usr/bin/python3", str(ROOT / "src/preview.py"), str(session), "--fullscreen",
            ], env=env, stdout=log, stderr=subprocess.STDOUT)
        wait(lambda: stats()["frames"] >= 2, "viewer frames")
        client = Client(host)

        host_text = "from host\nβ 你好 👋"
        copy_from_host(host_text)
        key("F12")
        wait(lambda: stats()["armed"], "human control")

        session_set = rb"ncu_clipboard_source_v1#\d+\.published\(1\)"
        before = trace_count(session_set)
        action(SEND)
        wait(lambda: trace_count(session_set) > before, "session clipboard published")
        wait(lambda: stats()["armed"], "desktop focus after sending clipboard text")
        session_editor()
        key("ctrl+v")
        wait(lambda: buffer(session) == host_text, "multiline Unicode pasted in the session editor")

        key("End")
        key("x")
        session_text = host_text + "x"
        wait(lambda: buffer(session) == session_text, "distinct session text")
        key("ctrl+a")
        key("ctrl+c")
        host_set = rb" -> wl_data_device#\d+\.set_selection\("
        before = trace_count(host_set)
        action(GET)
        wait(lambda: trace_count(host_set) > before, "host clipboard published")
        host_editor()
        key("ctrl+v", app=APP)
        wait(lambda: buffer(host) == session_text, "session text pasted in the host editor")
        print("PASS: Multiline Unicode text survives both clipboard directions", flush=True)

        preserved = "keep the host clipboard"
        copy_from_host(preserved)
        wait(lambda: stats()["armed"], "human input on refocus")
        session_editor()
        key("End")
        key("y")
        key("ctrl+a")
        key("ctrl+c")
        wait(lambda: buffer(session) == session_text + "y", "new session clipboard source")
        receive = rb" -> ext_data_control_offer_v1#\d+\.receive\("
        before = trace_count(receive)
        os.kill(source_pid, signal.SIGSTOP)
        try:
            action(GET)
            wait(lambda: trace_count(receive) > before, "pending clipboard read")
            key("F12")
            wait(lambda: stats()["mode"] == 1, "return to agent")
        finally:
            os.kill(source_pid, signal.SIGCONT)
        host_editor()
        key("BackSpace", app=APP)
        wait(lambda: buffer(host) == "", "cleared host editor")
        key("ctrl+v", app=APP)
        wait(lambda: buffer(host) == preserved, "host clipboard survives cancellation")
        print("PASS: Returning control cancels a stalled session clipboard read", flush=True)

        if shutil.which("foot"):
            terminal_text = "terminal 学"
            copy_from_host(terminal_text)
            destination = session.parent / "terminal-paste.txt"
            request(session, dict(op="launch", command=[
                "foot", "--app-id", "clipboard-terminal", "--", "sh", "-c",
                'stty -echo -icanon && head -c "$1" > "$2"',
                "clipboard-test", str(len(terminal_text.encode())), str(destination),
            ]))
            wait(lambda: any(window["app_id"] == "clipboard-terminal"
                             for window in request(session, dict(op="status"))["windows"]), "terminal")
            key("F12")
            wait(lambda: stats()["armed"], "terminal takeover")
            before = trace_count(session_set)
            action(SEND)
            wait(lambda: trace_count(session_set) > before and stats()["armed"], "terminal clipboard")
            key("ctrl+shift+v")
            wait(lambda: destination.read_text() == terminal_text, "terminal paste")
            print("PASS: Ctrl+Shift+V pastes clipboard text in Foot", flush=True)
    finally:
        if client:
            client.close()
        if viewer:
            viewer.terminate()
            viewer.wait(timeout=5)
        for path in reversed(sessions):
            subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(path)], stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
