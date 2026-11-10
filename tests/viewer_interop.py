"""Run Rust production/native lifetime assertions against disposable desktops."""
import os
from pathlib import Path
import subprocess
import sys
from mcp_client import ROOT
sys.path.insert(0, str(ROOT/'src'))
from ncu import read_session, request
sessions = []
try:
    for _ in range(2):
        sessions.append(Path(subprocess.check_output([str(ROOT/'ncu'), 'start', '--backend', 'headless'], text=True).strip()))
    host, child = map(read_session, sessions)
    request(sessions[1], dict(op='launch', command=['/usr/bin/python3', str(ROOT/'tests/preview_fixture.py')]))
    env = os.environ | host['app_env'] | dict(GTK_A11Y='none', NCU_INTEROP_ENDPOINT=child['preview_socket'], NCU_INTEROP_NODE=child['render_node'])
    subprocess.run(['cargo', 'test', '--locked', '--manifest-path', str(ROOT/'rust/Cargo.toml'), 'native_textures_survive_disconnect', '--', '--ignored', '--nocapture'], env=env, check=True, timeout=120)
    print('PASS: direct Rust DMA-BUF/SHM textures survive disconnect and replacement; retired GBM devices release on GTK thread')
finally:
    for session in reversed(sessions):
        subprocess.run([str(ROOT/'ncu'), 'stop', '--session', str(session)], stdout=subprocess.DEVNULL)
