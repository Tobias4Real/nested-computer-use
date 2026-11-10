"""Sample both viewer implementations on identical disposable desktops.

No host input, optional Python packages, or statistical performance claims.
The minimized/idle bounds catch runaway capture independently of CPU hardware.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from mcp_client import ROOT
sys.path.insert(0, str(ROOT / "src"))
from ncu import read_session, request

out = ROOT / "build/validation/viewer-resources"
out.mkdir(parents=True, exist_ok=True)
sessions = []
viewer = None
fixture = None
results = []


def wait(check, description, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(.05)
    raise AssertionError("Timed out: " + description)


def start():
    path = Path(subprocess.check_output([str(ROOT / "ncu"), "start", "--backend", "headless"], text=True).strip())
    sessions.append(path)
    return path


def cpu_and_rss(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks = int(fields[11]) + int(fields[12])
    rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
    return ticks, rss


try:
    host, child = start(), start()
    fixture = request(child, dict(op="launch", command=["/usr/bin/python3", str(ROOT / "tests/preview_fixture.py")]))["pid"]
    wait(lambda: request(child, dict(op="status"))["windows"], "fixture")
    for implementation in ("c", "rust"):
        for shm in (False, True):
            name = implementation + ("-shm" if shm else "-gpu")
            stats_path = out / (name + ".json")
            stats_path.unlink(missing_ok=True)
            env = os.environ | read_session(host)["app_env"] | dict(
                NCU_VIEWER=implementation, NCU_PREVIEW_STATS=str(stats_path), GTK_A11Y="none")
            with (out / (name + ".log")).open("w") as log:
                viewer = subprocess.Popen([str(ROOT / "ncu"), "preview", "--session", str(child), "--fullscreen"] + (["--shm"] if shm else []), env=env, stdout=log, stderr=subprocess.STDOUT)
            def stats():
                return json.loads(stats_path.read_text())
            wait(lambda: stats()["frames"] > 5, name + " frames")
            assert stats()["transport"] == ("shm" if shm else "dmabuf"), stats()
            for phase in ("active", "idle", "minimized"):
                if phase == "idle":
                    os.kill(fixture, signal.SIGSTOP)
                elif phase == "minimized":
                    os.kill(fixture, signal.SIGCONT)
                    request(host, dict(op="window", action="minimize", app="ncu-preview"))
                time.sleep(1.5)  # Drain the single in-flight frame before sampling.
                first = stats()
                ticks, rss = cpu_and_rss(viewer.pid)
                began = time.monotonic()
                time.sleep(3)
                last = stats()
                end_ticks, end_rss = cpu_and_rss(viewer.pid)
                elapsed = time.monotonic() - began
                frames = last["frames"] - first["frames"]
                if phase == "active":
                    assert frames > 30, (first, last)
                else:
                    assert frames <= 3, (phase, first, last)
                assert last["allocations"] <= 3, last
                result = dict(implementation=implementation, transport=last["transport"], phase=phase,
                              fps=round(frames / (last["time"] - first["time"] or elapsed), 2),
                              cpu_percent=round((end_ticks - ticks) / os.sysconf("SC_CLK_TCK") / elapsed * 100, 2),
                              rss_mib=round(end_rss / 1024**2, 2), rss_delta_bytes=end_rss-rss,
                              allocations=last["allocations"])
                results.append(result)
                print(json.dumps(result), flush=True)
            viewer.terminate()
            viewer.wait(timeout=5)
            viewer = None
finally:
    if fixture:
        try:
            os.kill(fixture, signal.SIGCONT)
        except ProcessLookupError:
            pass
    if viewer and viewer.poll() is None:
        viewer.terminate()
        viewer.wait(timeout=5)
    for path in reversed(sessions):
        subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(path)], stdout=subprocess.DEVNULL)
    (out / "results.json").write_text(json.dumps(results, indent=2) + "\n")
