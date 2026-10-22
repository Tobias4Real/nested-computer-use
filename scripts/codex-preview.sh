#!/usr/bin/env bash
# Keep this wrapper running: closing the preview unregisters MCP and stops NCU.
set -euo pipefail

if [[ ${1-} == -- ]]; then shift; fi
if (( $# == 0 )); then
    echo "Usage: $0 [--] <program> [args...]" >&2
    exit 2
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."
ncu="$PWD/ncu"
name=nested_computer_use

# Validate config before treating a missing entry as available.
codex mcp list --json >/dev/null
if codex mcp get "$name" --json >/dev/null 2>&1; then
    echo "MCP '$name' already exists; remove it or use a different name before running this script." >&2
    exit 1
fi

session=
preview_pid=
registered=0

cleanup() {
    local result=$?
    trap - EXIT
    trap '' INT TERM HUP
    if [[ -n $preview_pid ]]; then
        kill "$preview_pid" 2>/dev/null || true
        wait "$preview_pid" 2>/dev/null || true
    fi
    if (( registered )); then
        # Leave an entry alone if someone replaced it during this run.
        if codex mcp get "$name" --json | /usr/bin/python3 -c '
import json, sys
entry = json.load(sys.stdin)
transport = entry.get("transport", {})
sys.exit(0 if transport.get("command") == sys.argv[1] and
         transport.get("args") == ["mcp", "--session", sys.argv[2]] else 1)
' "$ncu" "$session"; then
            if ! codex mcp remove "$name"; then
                echo "Could not remove MCP '$name'; run: codex mcp remove $name" >&2
                result=1
            fi
        else
            echo "MCP '$name' is absent, changed, or unreadable; leaving configuration alone." >&2
        fi
    fi
    if [[ -n $session ]]; then
        if ! "$ncu" stop --session "$session"; then
            echo "NCU stop failed (the session may already have stopped): $session" >&2
            result=1
        fi
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Start the preview separately so its lifetime can be waited on.
session=$("$ncu" start --backend headless)
echo "Session: $session"
"$ncu" launch --session "$session" -- "$@"
codex mcp add "$name" -- "$ncu" mcp --session "$session"
registered=1
echo "MCP '$name' registered. Close the preview or press Ctrl-C to remove it and stop NCU." >&2
"$ncu" preview --session "$session" &
preview_pid=$!
wait "$preview_pid"
preview_pid=
