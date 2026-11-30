"""Run Rust production/native lifetime assertions against disposable desktops."""
import os
from pathlib import Path
import subprocess
import sys
import time
from mcp_client import Client, ROOT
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
    deadline = time.monotonic() + 8
    while not any(w['app_id'] == 'preview-target' for w in request(sessions[1], dict(op='status'))['windows']):
        assert time.monotonic() < deadline, 'clipboard selection fixture failed to start'
        time.sleep(.05)
    client = Client(sessions[1])
    try:
        for tool, args in [
            ('get_app_state', {}),
            ('type_text', dict(text='original nested clipboard')),
            ('press_key', dict(key='ctrl+a')),
            ('press_key', dict(key='ctrl+c')),
        ]:
            result = client.call(tool, dict(app='preview-target', **args))
            assert not result.get('isError'), result
    finally:
        client.close()
    env.update(NCU_INTEROP_SESSION=str(sessions[1]), NCU_INTEROP_CLI=str(ROOT/'ncu'))
    subprocess.run(['cargo', 'test', '--locked', '--manifest-path', str(ROOT/'rust/Cargo.toml'), 'native_clipboard_publication_and_paste_lifetime', '--', '--ignored', '--nocapture'], env=env, check=True, timeout=120)
    print('PASS: stale clipboard publication preserves the selection, oversized host text is rejected, and active pastes survive replacement')
finally:
    for session in reversed(sessions):
        subprocess.run([str(ROOT/'ncu'), 'stop', '--session', str(session)], stdout=subprocess.DEVNULL)
