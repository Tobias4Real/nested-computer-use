#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
/usr/bin/python3 -m compileall -q src tests
/usr/bin/python3 tests/unit.py
exec /usr/bin/python3 tests/run_validation.py "$@"
