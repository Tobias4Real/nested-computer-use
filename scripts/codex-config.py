#!/usr/bin/python3
"""Print a concrete Codex stdio MCP configuration; never changes user config."""

import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from ncu import read_session, ROOT

args = ["mcp"]
if len(sys.argv) > 1:
    path = str(Path(sys.argv[1]).resolve())
    read_session(path)
    args += ["--session", path]
print("[mcp_servers.nested_computer_use]")
print("command = " + json.dumps(str(ROOT / "ncu")))
print("args = " + json.dumps(args))
print("startup_timeout_sec = 10\ntool_timeout_sec = 150")
