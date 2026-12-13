"""A paused session must leave a standalone startup diagnostic on stderr."""
import os
from pathlib import Path
import signal
import subprocess
import sys

from mcp_client import ROOT
sys.path.insert(0, str(ROOT / "src"))
from ncu import preview_binary, read_session

sessions = []
compositor = None
try:
    for _ in range(2):
        sessions.append(Path(subprocess.check_output(
            [str(ROOT / "ncu"), "start", "--backend", "headless"], text=True).strip()))
    host, child = map(read_session, sessions)
    compositor = child["compositor_pid"]
    os.kill(compositor, signal.SIGSTOP)
    # Run the viewer itself: the Python launcher's preliminary supervisor status
    # check would wait on the paused compositor before reaching viewer startup.
    result = subprocess.run([
        str(preview_binary()), child["preview_socket"], child["id"], child["render_node"]
    ], env=os.environ | host["app_env"] | dict(GTK_A11Y="none"),
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 1, result
    assert "connection timed out" in result.stderr.lower(), result.stderr
    print("PASS: standalone startup timeout exits 1 and reports its reason on stderr")
finally:
    if compositor is not None:
        try:
            os.kill(compositor, signal.SIGCONT)
        except ProcessLookupError:
            pass
    for path in reversed(sessions):
        subprocess.run([str(ROOT / "ncu"), "stop", "--session", str(path)],
                       stdout=subprocess.DEVNULL)
