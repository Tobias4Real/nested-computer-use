"""Check real Wayland keyboard typing in Helium's omnibox and a text field.

Uses a disposable nested session/profile and reads only that session's clipboard
as test telemetry. The text is always inserted via the MCP type_text action.
"""

import json, shutil, string, subprocess, sys, time
from pathlib import Path
from mcp_client import Client, ROOT

sys.path.insert(0, str(ROOT / "src"))
from ncu import request

URL = "https://www.youtube.com/@DoshDoshington/videos"


def until(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("Browser test timed out")


def run():
    if not shutil.which("helium") or not shutil.which("wl-paste"):
        print("SKIP: Helium text regression requires helium and wl-paste")
        return
    session = None
    client = None
    results = []
    try:
        session = Path(
            subprocess.check_output(
                [str(ROOT / "ncu"), "start", "--backend", "headless"], text=True
            ).strip()
        )
        page = session.parent / "text.html"
        page.write_text(
            '<!doctype html><meta charset="utf-8"><title>NCU text fixture</title>'
            '<textarea autofocus style="width:95vw;height:85vh"></textarea>'
        )
        request(
            session,
            dict(
                op="launch",
                command=[
                    "helium",
                    "--ozone-platform=wayland",
                    "--user-data-dir=" + str(session.parent / "helium-profile"),
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-dev-shm-usage",
                    page.as_uri(),
                ],
            ),
        )
        until(
            lambda: any(
                w["app_id"] == "helium"
                for w in request(session, dict(op="status"))["windows"]
            )
        )
        app = next(
            w["window_id"]
            for w in request(session, dict(op="status"))["windows"]
            if w["app_id"] == "helium"
        )
        client = Client(session)

        def call(name, **args):
            r = client.call(name, dict(app=app, **args))
            assert not r.get("isError"), r
            return r

        def copied_text():
            call("press_key", key="ctrl+a")
            call("press_key", key="ctrl+c")
            output = session.parent / "clipboard.json"
            output.unlink(missing_ok=True)
            # ncu launch supplies the private Wayland/runtime environment.
            request(
                session,
                dict(
                    op="launch",
                    command=[
                        "/usr/bin/python3",
                        "-c",
                        "import subprocess,sys,json; from pathlib import Path; "
                        'r=subprocess.run(["wl-paste","--no-newline"],capture_output=True,timeout=3); '
                        'p=Path(sys.argv[1]); t=p.with_suffix(".tmp"); '
                        't.write_text(json.dumps(dict(code=r.returncode,text=r.stdout.decode("utf-8"),error=r.stderr.decode("utf-8")))); t.replace(p)',
                        str(output),
                    ],
                ),
            )
            until(output.exists, 5)
            data = json.loads(output.read_text())
            assert data["code"] == 0, data
            return data["text"]

        cases = [
            URL,
            ".",
            "abcdefg.hij",
            string.ascii_letters + string.digits + string.punctuation,
            "space test . @ [ ]",
            "Unicode äéΩ中 . test",
        ]
        for target in ["text field", "address bar"]:
            # Reload the local fixture to start with a focused text field.
            if target == "text field":
                call("press_key", key="ctrl+r")
                until(
                    lambda: any(
                        "NCU text fixture" in w["title"]
                        for w in request(session, dict(op="status"))["windows"]
                    )
                )
                time.sleep(0.2)
                call("get_app_state")
                call("click", x=250, y=200)
            for value in cases:
                if target == "address bar":
                    call("press_key", key="ctrl+l")
                else:
                    call("press_key", key="ctrl+a")
                call("type_text", text=value)
                actual = copied_text()
                assert actual == value, dict(
                    target=target, expected=value, actual=actual
                )
                results.append(dict(target=target, text=value, exact=True))
        print(
            f"PASS: {len(results)} Helium punctuation/Unicode cases, including the reported URL",
            flush=True,
        )
    finally:
        out = ROOT / "build/validation/helium-text.json"
        out.parent.mkdir(exist_ok=True, parents=True)
        out.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")
        if client:
            client.close()
        if session:
            subprocess.run(
                [str(ROOT / "ncu"), "stop", "--session", str(session)], check=True
            )


if __name__ == "__main__":
    run()
