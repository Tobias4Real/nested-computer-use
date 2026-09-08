"""Live text delivery and receiver flow-control tests in disposable sessions.

Run python3 tests/text_input.py [--full] for GTK and Blender maximum-size tests.
No host input is injected. Fixtures only set up and report application buffers.
"""

import argparse, concurrent.futures, hashlib, json, os, select, signal, subprocess, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request


def until(check, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for test condition")


def run(full=False):
    results = []
    out = (
        ROOT
        / "build/validation"
        / ("text-input-full.json" if full else "text-input.json")
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    for app, slow in [
        ("text-fixture", False),
        ("text-fixture", True),
        ("blender", False),
    ]:
        session = None
        client = None
        pid = None
        stopped = False
        try:
            session = Path(
                subprocess.check_output(
                    [str(ROOT / "ncu"), "start", "--backend", "headless"], text=True
                ).strip()
            )
            fixture = str(ROOT / "tests/text_fixture.py")
            command = (
                ["blender", "--factory-startup", "--python", fixture, "--", "--blender"]
                if app == "blender"
                else ["/usr/bin/python3", fixture] + (["--slow"] if slow else [])
            )
            pid = request(session, dict(op="launch", command=command))["pid"]
            state_path = session.parent / "text-fixture.json"
            until(state_path.exists, 30)
            client = Client(session)

            def raw(name, **args):
                return client.call(name, dict(app=app, **args))

            def call(name, **args):
                r = raw(name, **args)
                assert not r.get("isError"), r
                return r

            def state():
                return json.loads(state_path.read_text())

            def exact(value):
                digest = hashlib.sha256(value.encode()).hexdigest()
                until(lambda: state()["sha256"] == digest, 10)
                assert state()["length"] == len(value)

            def clear():
                call("press_key", key="ctrl+a")
                call("press_key", key="BackSpace")
                exact("")

            call("get_app_state")
            if app == "blender":
                st = state()
                call("click", x=st["x"], y=st["y"])
            pattern = "abcXYZ0123 äéΩ中😀\n"
            texts = [
                ("slow" if slow else "mixed", (pattern * 120)[: 256 if slow else 2000])
            ]
            if not slow:
                texts += [
                    ("keymap changes", "".join(chr(0x4E00 + i) for i in range(513)) * 2)
                ]
                if full:
                    texts += [("maximum", (pattern * 8000)[:128000])]
            for label, text in texts:
                clear()
                start = time.monotonic()
                r = raw("type_text", text=text)
                if r.get("isError"):
                    # Some applications do substantial per-key work at this
                    # size. The overall deadline must stop them cleanly.
                    elapsed = time.monotonic() - start
                    assert app == "blender" and label == "maximum", r
                    assert "exceeded 120 seconds" in str(r), r
                    assert 120 <= elapsed < 130, elapsed
                    result = dict(
                        app=app,
                        case=label,
                        deadline=True,
                        characters_sent_at_most=len(text),
                        characters_observed=state()["length"],
                        seconds=round(elapsed, 3),
                    )
                    results.append(result)
                    print(json.dumps(result), flush=True)
                    clear()
                    call("type_text", text="after deadline")
                    exact("after deadline")
                    continue
                exact(text)
                delivery = r["structuredContent"]["text_input"]
                assert delivery["characters_sent"] == len(text)
                assert delivery["acknowledgement"] == "client_read"
                result = dict(
                    app=app,
                    case=label,
                    characters=len(text),
                    seconds=round(time.monotonic() - start, 3),
                    exact=True,
                )
                results.append(result)
                print(json.dumps(result), flush=True)

            if app != "text-fixture" or slow:
                continue
            clear()
            # A stopped receiver cannot answer our fresh ping, even if earlier
            # unrelated compositor pings were answered successfully.
            os.kill(pid, signal.SIGSTOP)
            stopped = True
            start = time.monotonic()
            r = raw("type_text", text="must not arrive")
            elapsed = time.monotonic() - start
            assert r.get("isError") and "1000 ms" in str(r), r
            assert 0.9 <= elapsed < 3, elapsed
            st = request(session, dict(op="status"))
            assert (
                not st["held_input"]["keys"] and not st["held_input"]["modifiers"]
            ), st
            os.kill(pid, signal.SIGCONT)
            stopped = False
            exact("")
            call("type_text", text="after timeout")
            exact("after timeout")
            results.append(
                dict(case="pong timeout and recovery", seconds=round(elapsed, 3))
            )

            for cancellation in ["manual", "mcp cancel", "mcp eof"]:
                clear()
                os.kill(pid, signal.SIGSTOP)
                stopped = True
                # Start a tool call without blocking this test's control path.
                ident = client.seq + 1
                client.process.stdin.write(
                    json.dumps(
                        dict(
                            jsonrpc="2.0",
                            id=ident,
                            method="tools/call",
                            params=dict(
                                name="type_text",
                                arguments=dict(app=app, text="cancelled"),
                            ),
                        )
                    )
                    + "\n"
                )
                client.process.stdin.flush()
                until(
                    lambda: request(session, dict(op="status"))["text_barrier_pending"],
                    0.8,
                )
                start = time.monotonic()
                if cancellation == "manual":
                    request(session, dict(op="mode", mode="manual"))
                elif cancellation == "mcp cancel":
                    client.process.stdin.write(
                        json.dumps(
                            dict(
                                jsonrpc="2.0",
                                method="notifications/cancelled",
                                params=dict(requestId=ident),
                            )
                        )
                        + "\n"
                    )
                    client.process.stdin.flush()
                else:
                    client.process.stdin.close()
                assert select.select([client.process.stdout], [], [], 2)[0]
                r = json.loads(client.process.stdout.readline())
                elapsed = time.monotonic() - start
                assert r.get("error") or r["result"].get("isError"), r
                assert elapsed < 0.5, elapsed
                st = request(session, dict(op="status"))
                assert st["mode"] == "manual" and not st["held_input"]["keys"], st
                os.kill(pid, signal.SIGCONT)
                stopped = False
                if cancellation == "mcp eof":
                    client.process.wait(timeout=2)
                else:
                    client.close()
                client = Client(session)
                request(session, dict(op="mode", mode="agent"))
                exact("")
                call("type_text", text="after cancel")
                exact("after cancel")
                results.append(dict(case=cancellation, seconds=round(elapsed, 3)))

            # Revoke while typing is actually progressing, not only during the
            # initial barrier. Paired key events leave no held modifiers/keys.
            clear()
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(raw, "type_text", text="a" * 128000)
                until(lambda: state()["length"] >= 64)
                start = time.monotonic()
                request(session, dict(op="mode", mode="manual"))
                r = future.result(timeout=2)
                assert r.get("isError"), r
                elapsed = time.monotonic() - start
                assert elapsed < 0.5, elapsed
                st = request(session, dict(op="status"))
                assert (
                    not st["held_input"]["keys"] and not st["held_input"]["modifiers"]
                ), st
                results.append(
                    dict(case="mid-text takeover", seconds=round(elapsed, 3))
                )
            request(session, dict(op="mode", mode="agent"))
            clear()
            call("type_text", text="after takeover")
            exact("after takeover")

            # A focus change must not redirect the remaining text to a new app.
            clear()
            os.kill(pid, signal.SIGSTOP)
            stopped = True
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(
                    raw, "type_text", text="must not move to another app"
                )
                until(
                    lambda: request(session, dict(op="status"))["text_barrier_pending"],
                    0.8,
                )
                other = request(
                    session,
                    dict(
                        op="launch",
                        command=[
                            "/usr/bin/python3",
                            str(ROOT / "tests/gtk_fixture.py"),
                            "focus-other",
                        ],
                    ),
                )["pid"]
                until(
                    lambda: any(
                        w["app_id"] == "focus-other" and w["active"]
                        for w in request(session, dict(op="status"))["windows"]
                    ),
                    0.8,
                )
                os.kill(pid, signal.SIGCONT)
                stopped = False
                r = future.result(timeout=2)
                assert r.get("isError") and "focus lost" in str(r), r
                exact("")
                until((session.parent / "focus-other.json").exists)
                other_state = json.loads(
                    (session.parent / "focus-other.json").read_text()
                )
                assert other_state["entry"] == "initial", other_state
                assert "must not" not in other_state["text"], other_state
                os.kill(other, signal.SIGTERM)
                results.append(dict(case="focus change rejects input"))
            call("get_app_state")
            call("type_text", text="after focus change")
            exact("after focus change")

            clear()
            os.kill(pid, signal.SIGSTOP)
            stopped = True
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(raw, "type_text", text="closed receiver")
                until(
                    lambda: request(session, dict(op="status"))["text_barrier_pending"],
                    0.8,
                )
                start = time.monotonic()
                os.kill(pid, signal.SIGKILL)
                stopped = False
                r = future.result(timeout=2)
                elapsed = time.monotonic() - start
                assert r.get("isError") and "application closed" in str(r), r
                assert elapsed < 0.5, elapsed
                assert not request(session, dict(op="status"))["text_barrier_pending"]
                results.append(dict(case="receiver closes", seconds=round(elapsed, 3)))
        finally:
            out.write_text(json.dumps(results, indent=2) + "\n")
            if stopped and pid:
                os.kill(pid, signal.SIGCONT)
            if client and client.process.poll() is None:
                client.close()
            if session:
                subprocess.run(
                    [str(ROOT / "ncu"), "stop", "--session", str(session)], check=True
                )
    print(
        "PASS: text delivery, receiver timeout, cancellation, and recovery", flush=True
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true")
    run(parser.parse_args().full)
