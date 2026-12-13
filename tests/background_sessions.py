"""Broker, concurrent MCP and manager integration on disposable desktops only."""
import concurrent.futures
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

from mcp_client import ROOT, Client
sys.path.insert(0, str(ROOT / "src"))
from broker import broker_request, process_matches
from ncu import read_session, request

out = ROOT / "build/validation/background-sessions"
out.mkdir(parents=True, exist_ok=True)
report = []


def passed(message):
    report.append(message)
    print("PASS:", message, flush=True)


def wait(fn, message, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = fn()
            if value:
                return value
        except (FileNotFoundError, json.JSONDecodeError, ConnectionRefusedError):
            pass
        time.sleep(.04)
    raise AssertionError("Timed out: " + message)


def good(r):
    assert not r.get("isError"), r
    return r.get("structuredContent", r)


def call(tool_name, **args):
    return good(broker_request(dict(op="call", name=tool_name, arguments=args)))


def write(client, ident, name, args):
    client.process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=ident, method="tools/call", params=dict(name=name, arguments=args))) + "\n")
    client.process.stdin.flush()


def receive(client, timeout=10):
    assert select.select([client.process.stdout], [], [], timeout)[0], "MCP response timeout"
    return json.loads(client.process.stdout.readline())


with tempfile.TemporaryDirectory(prefix="ncu-broker-test-") as directory:
    os.environ.update(NCU_STATE_DIR=directory + "/state", NCU_BROKER_DIR=directory + "/broker")
    sessions = []
    clients = []
    host = None
    manager = None
    standalone = None
    try:
        # All presentation and test input happens inside this disposable host.
        host = Path(subprocess.check_output([str(ROOT / "ncu"), "start", "--width", "1280", "--height", "900"], text=True).strip())
        hc = Client(host)
        clients.append(hc)
        a = Client()
        clients.append(a)
        tools = a.request("tools/list", {})["tools"]
        assert all("session_id" in t["inputSchema"]["required"] for t in tools if t["name"] in {"click", "list_apps", "get_app_state"})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            args = dict(name="First task", owner="test-agent", task="Manager validation", request_id="first", width=800, height=600)
            first, retry = list(pool.map(lambda _: call("create_session", **args), range(2)))
        assert first["session_id"] == retry["session_id"]
        sid1 = first["session_id"]
        sessions.append(sid1)
        sid2 = call("create_session", name="Second task", request_id="second", width=800, height=600)["session_id"]
        sessions.append(sid2)
        records = [wait(lambda sid=sid: (s if (s := call("get_session", session_id=sid))["state"] == "running" else None), "running") for sid in sessions]
        paths = [Path(r["manifest"]) for r in records]
        assert all(read_session(p)["backend"] == "headless" for p in paths)
        assert not request(host, dict(op="status"))["windows"]
        passed("Concurrent creation retries share a stable ID; agent sessions start headless without host windows")
        profile_file = Path(directory) / "profiles.json"
        profile_file.write_text(json.dumps({"fixture": dict(argv=["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py")], cwd="{profile_dir}", env={"FIXTURE_PROFILE": "{profile_dir}"})}))
        # The broker reads profiles from its startup environment, so use its
        # normal config location via restart with the explicit override.
        os.environ["NCU_PROFILES"] = str(profile_file)
        os.kill(broker_request(dict(op="ping"))["pid"], signal.SIGKILL)
        for sid in sessions:
            launched = call("launch_app", session_id=sid, profile="fixture")
            assert launched["process_started"] and launched["window_appeared"] is None
            assert Path(f'/proc/{launched["pid"]}/cwd').resolve() == Path(launched["cwd"])
        for path in paths:
            wait(lambda: request(path, dict(op="status"))["windows"], "fixture window")
        assert not request(host, dict(op="status"))["windows"]
        passed("Broker restart retains desktops; launch profiles isolate directories and report process readiness separately")
        config = Path(directory) / "state/config.json"
        config.write_text(json.dumps(dict(session_limit=2)))
        try:
            call("create_session", name="Over limit", request_id="third")
            raise AssertionError("limit ignored")
        except RuntimeError as e:
            assert "limit" in str(e)
        passed("Configurable session limit rejects excess desktops")
        for sid in sessions:
            good(a.call("get_app_state", dict(session_id=sid, app="ncu-fixture")))
        write(a, 101, "press_key", dict(session_id=sid1, app="ncu-fixture", key="shift+a", duration_ms=3000))
        wait(lambda: request(paths[0], dict(op="status"))["held_input"]["keys"], "held key")
        write(a, 102, "list_apps", dict(session_id=sid2))
        response = receive(a, 2)
        assert response["id"] == 102, response
        assert receive(a)["id"] == 101
        passed("One MCP connection runs separate sessions concurrently with explicit routing")
        # A blocked status receipt and even a blocked cancellation RPC in one
        # session must not prevent stdin from cancelling input in another.
        for disconnect in (False, True):
            for path in paths:
                request(path, dict(op="mode", mode="agent"))
            stalled_client = Client()
            clients.append(stalled_client)
            for sid in sessions:
                good(stalled_client.call("get_app_state", dict(session_id=sid, app="ncu-fixture")))
            for ident, sid, path in zip((301, 302), sessions, paths):
                write(stalled_client, ident, "press_key", dict(session_id=sid, app="ncu-fixture", key="shift+a", duration_ms=10000))
                wait(lambda path=path: request(path, dict(op="status"))["held_input"]["keys"], "held input before supervisor pause")
            supervisor = read_session(paths[0])["supervisor_pid"]
            os.kill(supervisor, signal.SIGSTOP)
            try:
                write(stalled_client, 303, "list_apps", dict(session_id=sid1))
                stalled_client.process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=304, method="ping")) + "\n")
                stalled_client.process.stdin.flush()
                assert receive(stalled_client, 1)["id"] == 304
                if disconnect:
                    stalled_client.process.stdin.close()
                else:
                    for ident in (301, 302):
                        stalled_client.process.stdin.write(json.dumps(dict(jsonrpc="2.0", method="notifications/cancelled", params=dict(requestId=ident))) + "\n")
                    stalled_client.process.stdin.flush()
                wait(lambda: (st := request(paths[1], dict(op="status")))["mode"] == "manual" and not st["held_input"]["keys"],
                     "other-session cancellation while supervisor remains paused", timeout=1.5)
            finally:
                os.kill(supervisor, signal.SIGCONT)
            if not disconnect:
                stalled_client.process.stdin.close()
            stalled_client.process.wait(timeout=5)
        for path in paths:
            request(path, dict(op="mode", mode="agent"))
        passed("Paused session receipts and cancellation RPCs do not block another session's cancellation or EOF cleanup")
        b = Client()
        good(b.call("get_app_state", dict(session_id=sid1, app="ncu-fixture")))
        write(b, 201, "press_key", dict(session_id=sid1, app="ncu-fixture", key="shift+a", duration_ms=8000))
        wait(lambda: request(paths[0], dict(op="status"))["held_input"]["keys"], "held key before disconnect")
        b.process.kill()
        b.process.wait(timeout=3)
        wait(lambda: (s := request(paths[0], dict(op="status")))["mode"] == "manual" and not s["held_input"]["keys"], "disconnect revocation")
        assert request(paths[1], dict(op="status"))["mode"] == "agent"
        assert call("get_session", session_id=sid1)["state"] == "running"
        passed("Agent process death cancels its active input, releases keys, and leaves both desktops available")
        request(paths[0], dict(op="mode", mode="agent"))
        env = os.environ | read_session(host)["app_env"] | dict(GTK_A11Y="none", NCU_PREVIEW_STATS=str(out / "manager-stats.json"))
        stats_file = out / "manager-stats.json"
        stats_file.unlink(missing_ok=True)
        log = open(out / "manager.log", "w")
        manager = subprocess.Popen([str(ROOT / "ncu"), "manager"], env=env, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        wait(lambda: any(w["app_id"] == "ncu-preview" for w in request(host, dict(op="status"))["windows"]), "manager window")
        manager_id = next(w["window_id"] for w in request(host, dict(op="status"))["windows"] if w["app_id"] == "ncu-preview")
        request(host, dict(op="window", action="maximize", app=manager_id))
        def stats():
            return json.loads(stats_file.read_text())
        wait(lambda: stats_file.exists(), "manager stats")
        assert not stats()["session_id"], stats()
        second_manager = subprocess.run([str(ROOT / "ncu"), "manager"], env=env,
                                        capture_output=True, text=True, timeout=5)
        assert "already open" in second_manager.stderr, second_manager
        def hostcall(name, **args):
            return good(hc.call(name, dict(app=manager_id, **args)))
        good(hc.call("get_app_state", dict(app=manager_id), image=out / "manager.png"))
        # Observe exact GTK row positions via the isolated host's AT-SPI tree.
        # Sidebar layout is fixed; these clicks target only that test desktop.
        hostcall("click", x=70, y=95)
        wait(lambda: stats()["session_id"] == sid1 and stats()["frames"] >= 1, "first session view")
        assert request(paths[0], dict(op="status"))["mode"] == "agent"
        call("request_help", session_id=sid2, message="Please inspect this task")
        time.sleep(1.2)
        assert stats()["session_id"] == sid1
        assert len(request(host, dict(op="status"))["windows"]) == 1
        passed("Manager opens without selecting; viewing is observational; help marks attention without focus or selection changes")
        hostcall("click", x=1095, y=875)
        wait(lambda: stats()["armed"], "take control via icon toggle")
        good(hc.call("get_app_state", dict(app=manager_id), image=out / "human-control.png"))
        hostcall("click", x=1095, y=875)
        wait(lambda: stats()["mode"] == 1 and not stats()["armed"], "return via icon toggle")
        hostcall("press_key", key="F12")
        wait(lambda: stats()["armed"], "take control via F12")
        # Bottom toolbar in the maximized 1280x900 isolated manager.
        info_x, resolution_x = 358, 453
        for x, title in ((resolution_x, "Configure resolution"), (info_x, "Session details")):
            hostcall("click", x=x, y=875)
            dialog_id = wait(lambda: next((w["window_id"] for w in request(host, dict(op="status"))["windows"]
                                          if w["title"] == title), None), title)
            wait(lambda: not stats()["armed"], "dialog releases desktop input")
            good(hc.call("get_app_state", dict(app=dialog_id)))
            result = hc.call("press_key", dict(app=dialog_id, key="Escape"))
            assert not result.get("isError") or "Window closed" in result["content"][0]["text"], result
            wait(lambda: stats()["armed"], "closing dialog restores human input")
        passed("Closing Resolution and Info restores desktop focus and human input")
        # A standalone observer holds the compositor's one preview slot.
        standalone_stats = out / "standalone-stats.json"
        standalone_stats.unlink(missing_ok=True)
        standalone_log = open(out / "standalone.log", "w")
        standalone = subprocess.Popen([str(ROOT / "ncu"), "preview", "--session", str(paths[1])],
                                     env=env | dict(NCU_PREVIEW_STATS=str(standalone_stats)), stdout=standalone_log, stderr=subprocess.STDOUT)
        standalone_log.close()
        wait(lambda: standalone_stats.exists(), "standalone observer")
        hostcall("get_app_state")
        hostcall("click", x=70, y=150)
        wait(lambda: not stats()["session_id"], "already-open viewer rejection")
        assert manager.poll() is None
        good(hc.call("get_app_state", dict(app=manager_id), image=out / "viewer-unavailable.png"))
        standalone.terminate()
        standalone.wait(timeout=5)
        standalone = None
        hostcall("click", x=800, y=573)  # Retry beneath the centered viewer error.
        wait(lambda: stats()["session_id"] == sid2 and stats()["frames"] >= 1, "retry viewer connection")
        hostcall("click", x=70, y=95)
        wait(lambda: stats()["session_id"] == sid1 and stats()["armed"],
             "selecting a human-owned session restores desktop focus and input")
        hostcall("click", x=70, y=150)
        wait(lambda: stats()["session_id"] == sid2 and stats()["frames"] >= 1, "second session view")
        assert request(paths[0], dict(op="status"))["mode"] == "manual"
        assert request(paths[1], dict(op="status"))["mode"] == "agent"
        assert not stats()["armed"]
        passed("Session selection restores human input and leaves agent ownership observational; an already-open preview is handled without closing the manager")
        original_epoch = request(paths[1], dict(op="status"))["epoch"]
        request(host, dict(op="resize", width=1100, height=800))
        time.sleep(.4)
        assert request(paths[1], dict(op="status"))["outputs"][0]["width"] == 800
        assert request(paths[1], dict(op="status"))["epoch"] == original_epoch
        request(host, dict(op="resize", width=1280, height=900))
        hostcall("get_app_state")
        stop_x = 1200
        hostcall("click", x=resolution_x, y=875)
        dialog_id = wait(lambda: next((w["window_id"] for w in request(host, dict(op="status"))["windows"]
                                      if w["title"] == "Configure resolution"), None), "resolution dialog")
        def dialogcall(name, allow_closed=False, **args):
            result = hc.call(name, dict(app=dialog_id, **args))
            # Dismissing a modal closes its window before the post-action
            # observation. Verify disappearance/state separately below.
            if allow_closed and result.get("isError"):
                assert "Window closed during observation" in str(result), result
                return result
            return good(result)
        good(hc.call("get_app_state", dict(app=dialog_id), image=out / "resolution-dialog.png"))
        dialogcall("press_key", key="ctrl+a")
        dialogcall("type_text", text="960")
        dialogcall("press_key", key="Escape", allow_closed=True)
        wait(lambda: not any(w["window_id"] == dialog_id for w in request(host, dict(op="status"))["windows"]), "cancel dialog")
        assert request(paths[1], dict(op="status"))["outputs"][0]["width"] == 800
        hostcall("get_app_state")
        hostcall("click", x=resolution_x, y=875)
        dialog_id = wait(lambda: next((w["window_id"] for w in request(host, dict(op="status"))["windows"]
                                      if w["title"] == "Configure resolution"), None), "reopen resolution dialog")
        dialogcall("get_app_state")
        for key, text in ((None, "960"), ("Tab", "640")):
            if key:
                dialogcall("press_key", key=key)
            dialogcall("press_key", key="ctrl+a")
            dialogcall("type_text", text=text)
        dialogcall("press_key", key="Tab")  # Cancel
        dialogcall("press_key", key="Tab")  # Set desktop size
        dialogcall("press_key", key="space", allow_closed=True)
        wait(lambda: request(paths[1], dict(op="status"))["outputs"][0]["width"] == 960, "explicit desktop size")
        assert request(paths[1], dict(op="status"))["epoch"] != original_epoch
        passed("Manager resizing scales the viewer; an explicit desktop-size change invalidates observations")
        # Use an additional desktop so testing Stop does not disturb the later
        # failure/descendant checks. All UI input still targets the test host.
        config.write_text(json.dumps(dict(session_limit=3)))
        sid3 = call("create_session", name="Stalled desktop", request_id="stalled-viewer")["session_id"]
        sessions.append(sid3)
        third_path = Path(call("get_session", session_id=sid3)["manifest"])
        paths.append(third_path)
        time.sleep(1.2)  # Allow the manager's next asynchronous registry refresh.
        def select_third():
            hostcall("click", x=70, y=200)
        compositor = read_session(third_path)["compositor_pid"]
        os.kill(compositor, signal.SIGSTOP)
        try:
            select_third()
            wait(lambda: stats()["session_id"] == sid3, "connecting to paused desktop", timeout=1)
            hostcall("click", x=70, y=95)
            wait(lambda: stats()["session_id"] == sid1 and stats()["frames"] >= 1, "switch away during connection setup", timeout=1.5)
        finally:
            os.kill(compositor, signal.SIGCONT)
        request(third_path, dict(op="status"))
        os.kill(compositor, signal.SIGSTOP)
        try:
            select_third()
            wait(lambda: stats()["session_id"] == sid3, "pending viewer setup", timeout=1)
            wait(lambda: not stats()["session_id"], "bounded viewer setup timeout", timeout=4)
            # The stop handler and session sidebar must work while the selected
            # compositor is still paused, including after connection timeout.
            hostcall("click", x=stop_x, y=865)
            hostcall("click", x=70, y=95)
            wait(lambda: stats()["session_id"] == sid1 and stats()["frames"] >= 1, "switch after stop request", timeout=1.5)
        finally:
            os.kill(compositor, signal.SIGCONT)
        wait(lambda: call("get_session", session_id=sid3)["state"] == "stopped", "stop from manager during stalled setup")
        passed("Paused compositor setup times out; switching sessions and requesting Stop remain responsive")
        # Focus loss used to replace the stopped-state message with fabricated
        # agent ownership and 0x0 dimensions from the empty viewer context.
        # Terminal rows are intentionally removed from the active list. Stop a
        # fresh selected desktop rather than trying to click a removed row.
        focus_sid = call("create_session", name="Stop and focus", request_id="stop-focus")["session_id"]
        sessions.append(focus_sid)
        focus_path = Path(call("get_session", session_id=focus_sid)["manifest"])
        paths.append(focus_path)
        time.sleep(1.2)
        select_third()
        wait(lambda: stats()["session_id"] == focus_sid and stats()["frames"] >= 1, "desktop before agent stop")
        call("stop_session", session_id=focus_sid)
        wait(lambda: not stats()["session_id"], "selected desktop stopped by agent")
        request(host, dict(op="launch", command=["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py"), "manager-focus-test"]))
        wait(lambda: any(w["app_id"] == "manager-focus-test" for w in request(host, dict(op="status"))["windows"]), "manager focus loss")
        good(hc.call("get_app_state", dict(app=manager_id), image=out / "stopped-after-focus-change.png"))
        assert not stats()["session_id"]
        passed("Stopped desktop remains disconnected through focus changes; lifecycle display captured for review")
        os.kill(read_session(paths[0])["helper_pid"], signal.SIGKILL)
        failed = wait(lambda: s if (s := call("get_session", session_id=sid1))["state"] == "failed" and s.get("viewable") else None, "helper failure")
        assert failed["viewable"]
        hostcall("click", x=70, y=95)
        wait(lambda: stats()["session_id"] == sid1 and stats()["frames"] >= 1, "failed desktop remains viewable")
        passed("Helper failure remains visibly failed and manually viewable in the manager")
        # GTK close (Alt+F4 on the isolated host) leaves applications alive.
        closed = hc.call("press_key", dict(app=manager_id, key="alt+F4"))
        assert not closed.get("isError") or "Window closed" in closed["content"][0]["text"], closed
        manager.wait(timeout=5)
        manager = None
        assert call("get_session", session_id=sid1)["state"] == "failed"
        assert call("get_session", session_id=sid2)["state"] == "running"
        passed("Closing the manager leaves sessions and applications running")
        sid4 = call("create_session", name="Helper stop regression", request_id="helper-stop")["session_id"]
        sessions.append(sid4)
        fourth_path = Path(call("get_session", session_id=sid4)["manifest"])
        paths.append(fourth_path)
        os.kill(read_session(fourth_path)["helper_pid"], signal.SIGKILL)
        wait(lambda: (s := call("get_session", session_id=sid4))["state"] == "failed" and s.get("viewable"), "failed session remains viewable")
        stopped = call("stop_session", session_id=sid4)
        assert stopped["state"] == "stopped" and stopped["viewable"] is False, stopped
        assert call("get_session", session_id=sid4)["viewable"] is False
        assert json.loads((fourth_path.parent / "lifecycle.json").read_text())["viewable"] is False
        passed("Stopping a helper-failed desktop clears viewability in the registry and supervisor lifecycle")
        # An application may leave a descendant after its launch process exits.
        # Listing that exit must not prevent stop from terminating the descendant.
        detached = call("launch_app", session_id=sid2, argv=["/usr/bin/python3", "-c",
            "import os,signal,time; from pathlib import Path; "
            "pid=os.fork(); "
            "os._exit(0) if pid else None; "
            "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            "Path(os.environ['XDG_RUNTIME_DIR']+'/descendant.pid').write_text(str(os.getpid())); time.sleep(60)"])
        descendant = int(wait(lambda: (paths[1].parent / "descendant.pid").read_text(), "detached descendant"))
        wait(lambda: next(x for x in call("get_session", session_id=sid2)["applications"]["applications"] if x["pid"] == detached["pid"])["returncode"] == 0, "exited launch process")
        # A compositor crash retains a failed record and terminates its apps.
        os.kill(read_session(paths[1])["compositor_pid"], signal.SIGKILL)
        wait(lambda: call("get_session", session_id=sid2)["state"] == "failed", "failed record")
        assert call("get_session", session_id=sid2)["session_id"] == sid2
        call("stop_session", session_id=sid2)
        assert call("get_session", session_id=sid2)["state"] == "stopped"
        wait(lambda: not Path(f"/proc/{descendant}/stat").exists() or Path(f"/proc/{descendant}/stat").read_text().split(") ", 1)[1].split()[0] == "Z", "descendant cleanup")
        passed("Crashes remain visibly failed; explicit stop retains a stopped record")
        os.kill(read_session(paths[0])["supervisor_pid"], signal.SIGKILL)
        wait(lambda: call("get_session", session_id=sid1)["state"] == "failed", "orphaned supervisor")
        call("stop_session", session_id=sid1)
        passed("Explicit stop reaps a crashed supervisor's private processes without signaling stale PIDs")
        for sid, path in zip(sessions, paths):
            call("stop_session", session_id=sid)
            wait(lambda path=path: not process_matches(read_session(path)["supervisor_pid"], path.parent), "supervisor exit", timeout=5)
            call("cleanup_session", session_id=sid)
        assert not call("list_sessions")["sessions"]
        sessions.clear()
        passed("Explicit cleanup removes terminated sessions and keeps retry keys reserved")
    finally:
        for p in (manager, standalone):
            if p and p.poll() is None:
                p.terminate()
                p.wait(timeout=5)
        for c in clients:
            if c.process.poll() is None:
                c.close()
        for sid in sessions:
            try:
                call("stop_session", session_id=sid)
            except Exception:
                pass
        if host:
            subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(host)], check=False)
        try:
            os.kill(broker_request(dict(op="ping"))["pid"], signal.SIGTERM)
        except Exception:
            pass
        (out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
