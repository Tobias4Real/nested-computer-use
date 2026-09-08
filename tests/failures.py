import concurrent.futures, json, os, signal, subprocess, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request, read_session

out = ROOT / "build/validation"
report = []


def fixture():
    s = Path(
        subprocess.check_output(
            [str(ROOT / "ncu"), "start", "--backend", "headless"], text=True
        ).strip()
    )
    request(
        s,
        dict(
            op="launch",
            command=["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py")],
        ),
    )
    for _ in range(100):
        if any(
            w["app_id"] == "ncu-fixture"
            for w in request(s, dict(op="status"))["windows"]
        ):
            break
        time.sleep(0.03)
    c = Client(s)
    r = c.call("get_app_state", dict(app="ncu-fixture"))
    assert not r.get("isError"), r
    return s, c


def held(s):
    for _ in range(100):
        st = request(s, dict(op="status"))
        if st.get("held_input", {}).get("buttons"):
            return
        time.sleep(0.03)
    raise AssertionError("Drag never started")


def stop(s):
    subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(s)], check=True)


def drag(c):
    return c.call(
        "drag",
        dict(
            app="ncu-fixture",
            from_x=300,
            from_y=300,
            to_x=700,
            to_y=400,
            mouse_button="middle",
            modifiers=["shift"],
            duration_ms=5000,
        ),
    )


for failure in ("helper", "compositor", "mcp_frontend"):
    s, c = fixture()
    try:
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pending = pool.submit(drag, c)
            held(s)
            if failure == "mcp_frontend":
                c.process.kill()
            else:
                os.kill(read_session(s)[failure + "_pid"], signal.SIGKILL)
            try:
                r = pending.result(timeout=8)
            except Exception:
                r = {"isError": True}
            assert r.get("isError"), r
        d = Client(s)
        if failure == "mcp_frontend":
            for _ in range(50):
                if request(s, dict(op="status")).get("mode") == "manual":
                    break
                time.sleep(0.02)
            assert request(s, dict(op="status"))["mode"] == "manual"
            # The compositor releases both held Shift and MMB into the application.
            time.sleep(0.1)
            events = json.loads((s.parent / "ncu-fixture.json").read_text())["events"]
            assert any(e["type"] == "7" and e["button"] == 2 for e in events), events
            assert any(e["type"] == "9" and e["key"] == 65505 for e in events), events
        r = d.call("press_key", dict(app="ncu-fixture", key="x"))
        assert r.get("isError"), r
        d.close()
        report.append(
            f"{failure}: in-flight action aborted and subsequent agent input refused"
        )
        print("PASS:", report[-1], flush=True)
    finally:
        if c.process.poll() is None:
            c.close()
        stop(s)
(out / "failure-tests.json").write_text(json.dumps(report, indent=2))
