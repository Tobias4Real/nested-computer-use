"""Launch the native buffer viewer using only the selected session endpoint."""
import os
import sys
from pathlib import Path
from ncu import read_session, request

session = sys.argv[1]
manifest = read_session(session)
request(session, dict(op="status"))  # Reject stopped/stale manifests.
endpoint = manifest.get("preview_socket")
if not endpoint or Path(endpoint).parent != Path(manifest["runtime"]):
    raise RuntimeError("Rebuild NCU and start a new session for the buffer preview")
binary = Path(__file__).resolve().parent.parent / "build/ncu-preview"
os.execv(str(binary), [str(binary), endpoint, manifest["id"], manifest["render_node"], *sys.argv[2:]])
