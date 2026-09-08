import argparse, json, os, subprocess, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request

p = argparse.ArgumentParser()
p.add_argument("--keep", action="store_true")
p.add_argument("--preview", action="store_true")
a = p.parse_args()
out = ROOT / "build/validation"
out.mkdir(exist_ok=True)
s = None
preview = None
success = False
try:
    s = Path(
        subprocess.check_output(
            [str(ROOT / "ncu"), "start", "--backend", "headless"], text=True
        ).strip()
    )
    for command in (
        [
            "blender",
            "--factory-startup",
            "--python",
            str(ROOT / "tests/blender_fixture.py"),
        ],
        ["/usr/bin/python3", str(ROOT / "tests/gtk_fixture.py")],
    ):
        r = request(s, dict(op="launch", command=command))
        assert "pid" in r, r
    for _ in range(300):
        apps = {w["app_id"] for w in request(s, dict(op="status"))["windows"]}
        if {"blender", "ncu-fixture"} <= apps and (
            s.parent / "blender-state.json"
        ).exists():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("App startup failed")
    if a.preview:
        preview = subprocess.Popen(
            ["/usr/bin/python3", str(ROOT / "src/preview.py"), str(s), "--minimized"]
        )
        time.sleep(0.8)
    for test in [
        "blender_milestone.py",
        "session_validation.py",
        "mcp_lifecycle.py",
        "native_isolation.py",
        "failures.py",
    ]:
        command = ["/usr/bin/python3", str(ROOT / "tests" / test)]
        if test not in ("native_isolation.py", "failures.py"):
            command.append(str(s))
        subprocess.run(command, check=True)
    if preview:
        assert preview.poll() is None, "Minimized local preview failed"
        preview.terminate()
        preview.wait(timeout=3)
        preview = None
        (out / "headless-preview.json").write_text(
            json.dumps(
                {
                    "tested": "MCP Blender navigation and all main session tests passed with the local GTK preview starting minimized",
                    "backend": "headless",
                    "preview_forwards_input": False,
                },
                indent=2,
            )
        )
    subprocess.run(
        [
            "/usr/bin/python3",
            str(ROOT / "scripts/capture_mcp.py"),
            "--out",
            str(out / "wire"),
            "--app",
            "blender",
            "--",
            str(ROOT / "ncu"),
            "mcp",
            "--session",
            str(s),
        ],
        check=True,
    )
    c = Client(s)
    r = c.call("get_app_state", dict(app="blender"), image=out / "blender-final.png")
    assert not r.get("isError")
    c.close()
    (out / "session.txt").write_text(str(s) + "\n")
    success = True
    if a.keep:
        (ROOT / "build/validated-session.txt").write_text(str(s) + "\n")
        if a.preview:
            subprocess.Popen(
                ["/usr/bin/python3", str(ROOT / "src/preview.py"), str(s)],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        print("Kept validated session:", s, flush=True)
finally:
    if preview:
        preview.terminate()
    if s and not (a.keep and success):
        subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(s)])
