"""Application-level pointer and timed-key guarantees in fresh isolated sessions."""
import concurrent.futures, json, subprocess, sys, tempfile, time
from pathlib import Path
from mcp_client import Client, ROOT
sys.path.insert(0, str(ROOT / 'src'))
from ncu import request


def until(fn, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError('Application event deadline')


def build_fixture():
    protocol = '/usr/share/wayland-protocols/stable/xdg-shell/xdg-shell.xml'
    generated = ROOT/'build/input-protocols'
    generated.mkdir(parents=True, exist_ok=True)
    for mode, suffix in [('client-header', 'h'), ('private-code', 'c')]:
        subprocess.run(['wayland-scanner', mode, protocol, str(generated / f'xdg-shell.{suffix}')], check=True)
    subprocess.run(['cc', '-g', '-Wall', '-Wno-unused-parameter', '-Ibuild/protocols', '-Ibuild/input-protocols',
                    'tests/input_fixture.c', 'build/input-protocols/xdg-shell.c',
                    *[f'build/protocols/{p}.c' for p in
                    ['pointer-constraints-unstable-v1', 'relative-pointer-unstable-v1']],
                    '-o', 'build/input-fixture', *subprocess.check_output(['pkg-config', '--cflags', '--libs', 'wayland-client'], text=True).split()], cwd=ROOT, check=True)


def run():
    build_fixture()
    results = []
    artifacts = ROOT/'build/validation'
    artifacts.mkdir(parents=True, exist_ok=True)
    for scale in (1, 2):
        client = None
        probe = None
        temporary = None
        if scale == 2:
            # Run the same supervisor with a test-only Bridge subclass that also
            # probes the helper directly, bypassing bridge coordinate validation.
            temporary = tempfile.TemporaryDirectory(prefix='ncu-helper-test-')
            session = Path(temporary.name)/'session'/'session.json'
            probe = subprocess.Popen(['/usr/bin/python3', __file__, '--supervise', str(session.parent)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            until(session.exists)
        else:
            session = Path(subprocess.check_output([str(ROOT/'ncu'), 'start', '--backend', 'headless', '--width', '1280', '--height', '960'], text=True).strip())
        try:
            request(session, dict(op='resize', width=1280, height=960, scale=scale))
            request(session, dict(op='launch', command=[str(ROOT/'build/input-fixture')]))
            path = session.parent/'input-events.jsonl'
            until(lambda: any(w['app_id']=='input-fixture' for w in request(session,dict(op='status'))['windows']))
            client = Client(session)
            def events():
                return [json.loads(line) for line in path.read_text().splitlines()]
            def call(name, **args):
                r = client.call(name, dict(app='input-fixture', **args))
                assert not r.get('isError'), r
                return r['structuredContent']
            def raw(name, **args):
                return client.call(name, dict(app='input-fixture', **args))
            def status(): return request(session, dict(op='status'))
            st = call('get_app_state')
            assert st['pointer']['epoch'] == st['epoch'], st
            call('click', x=640, y=480)
            position = status()['pointer']
            mark = len(events())
            moved = call('mouse_move', dx=40, dy=24)['pointer']
            assert abs(moved['x']-position['x']-40)<.1 and abs(moved['y']-position['y']-24)<.1, (position,moved)
            rel = until(lambda: [e for e in events()[mark:] if e['type']=='relative'])[-1]
            assert rel['dx']==40/scale and rel['dy']==24/scale, rel
            motion = [e for e in events()[mark:] if e['type']=='motion'][-1]
            # Infer the surface's screenshot origin for checking the unlock hint.
            origin = (moved['x']-motion['x']*scale, moved['y']-motion['y']*scale)
            call('press_key', key='l')
            until(lambda: any(e['type']=='locked' for e in events()))
            assert status()['pointer']['locked']
            if probe:
                until(lambda: (session.parent/'helper-probes.json').exists())
                assert json.loads((session.parent/'helper-probes.json').read_text()) == ['locked absolute', 'stale absolute', 'stale relative']
            mark = len(events())
            for name,args in [('click',dict(x=640,y=480)), ('scroll',dict(x=640,y=480,direction='down')), ('drag',dict(from_x=640,from_y=480,to_x=680,to_y=500))]:
                r = raw(name, **args)
                assert r.get('isError') and 'mouse_move' in str(r), r
            assert not any(e['type'] in ('button','axis') for e in events()[mark:]), events()[mark:]
            locked = call('mouse_move', dx=60, dy=-20)['pointer']
            assert locked['locked'] and locked['x']==moved['x'] and locked['y']==moved['y'], locked
            rel = [e for e in events()[mark:] if e['type']=='relative'][-1]
            assert (rel['dx'],rel['dy'])==(60/scale,-20/scale), rel
            restored = call('press_key', key='u')['pointer']
            assert not restored['locked'] and abs(restored['x']-(origin[0]+180*scale))<1 and abs(restored['y']-(origin[1]+160*scale))<1, (origin,restored)
            call('press_key', key='c')
            until(lambda: any(e['type']=='confined' for e in events()))
            assert not status()['pointer']['locked']
            call('click', x=640, y=480)
            call('press_key', key='u')
            for duration in (None, 1, 300):
                mark=len(events())
                call('press_key', key='shift+a', **({} if duration is None else dict(duration_ms=duration)))
                ev=events()[mark:]
                keys=[e for e in ev if e['type']=='key' and e['code']==30]
                elapsed=keys[-1]['time']-keys[0]['time']
                assert elapsed >= (150 if duration is None else duration)/1000-.005, (duration,ev)
                assert elapsed < (150 if duration is None else duration)/1000+.2, (duration,ev)
                shift=[e for e in ev if e['type']=='key' and e['code']==42]
                assert shift[0]['state']==1 and shift[-1]['state']==0 and shift[0]['time']<=keys[0]['time']<=keys[-1]['time']<=shift[-1]['time'], ev
            for invalid in (0,10001,1.5,True):
                assert raw('press_key',key='a',duration_ms=invalid).get('isError')
            mark=len(events())
            call('type_text',text='x'*128)
            ev=[e for e in events()[mark:] if e['type']=='key']
            assert len(ev)==256 and ev[-1]['time']-ev[0]['time']<1, ev[-2:]
            for interruption in ('takeover','resize','cancel','disconnect'):
                call('press_key', key='l')
                old_epoch=status()['epoch']
                other=Client(session)
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future=pool.submit(raw,'press_key',key='shift+a',duration_ms=10000)
                    until(lambda: status()['held_input']['modifiers'])
                    mark=len(events())
                    queued=pool.submit(other.call,'press_key',dict(app='input-fixture',key='b'))
                    time.sleep(.08)  # allow enqueue receipt before revocation
                    start=time.monotonic()
                    if interruption=='takeover': request(session,dict(op='mode',mode='manual'))
                    elif interruption=='resize': request(session,dict(op='resize',width=1280,height=960,scale=scale))
                    elif interruption=='cancel':
                        client.process.stdin.write(json.dumps(dict(jsonrpc='2.0',method='notifications/cancelled',params=dict(requestId=client.seq)))+'\n')
                        client.process.stdin.flush()
                    else: client.process.stdin.close()
                    assert future.result(timeout=2).get('isError')
                    assert queued.result(timeout=2).get('isError')
                    assert time.monotonic()-start<.5
                other.close()
                until(lambda: any(e['type']=='key' and e['code']==30 and e['state']==0 for e in events()[mark:]))
                ev=events()[mark:]
                assert any(e['type']=='key' and e['code']==42 and e['state']==0 for e in ev),ev
                assert any(e['type']=='mods' and e['mask']==0 for e in ev),ev
                assert not any(e['type']=='key' and e['code']==48 and e['state']==1 for e in ev),ev
                st=status()
                assert not st['held_input']['keys'] and not st['held_input']['modifiers']
                assert st['epoch'] != old_epoch and st['pointer']['epoch']==st['epoch'] and not st['pointer']['locked'], st
                assert any(e['type']=='unlocked' for e in ev), ev
                request(session,dict(op='mode',mode='agent'))
                if interruption=='disconnect':
                    client.process.wait(timeout=2)
                    client=Client(session)
                assert raw('mouse_move',dx=1,dy=1).get('isError')
                call('get_app_state')
                call('press_key', key='u')
            results.append(dict(scale=scale, pointer=True, duration=True, fast_text=True, interruptions=True, stale_queue=True))
            (artifacts/f'input-events-scale-{scale}.jsonl').write_text(path.read_text())
            if probe:
                (artifacts/'input-helper-probes.json').write_text((session.parent/'helper-probes.json').read_text())
            print(results[-1], flush=True)
        finally:
            if client and not client.process.stdin.closed: client.close()
            subprocess.run([str(ROOT/'ncu'),'stop','--session',str(session)],check=False)
            if probe: probe.wait(timeout=5)
            if temporary: temporary.cleanup()
    (ROOT/'build/validation/input-events.json').write_text(json.dumps(results,indent=2)+'\n')

def supervise(runtime):
    import ncu
    from bridge import Bridge

    class ProbeBridge(Bridge):
        def chord(self, key, epoch, duration_ms=150):
            super().chord(key, epoch, duration_ms)
            if key != 'l':
                return
            assert self.status()['pointer']['locked']
            checked = []
            for label, op, requested, args, message in [
                ('locked absolute', 'move', epoch, dict(x=1,y=1), 'mouse_move'),
                ('stale absolute', 'move', epoch-1, dict(x=1,y=1), 'ownership revoked'),
                ('stale relative', 'relative', epoch-1, dict(dx=500,dy=500), 'ownership revoked'),
            ]:
                try:
                    self.emit(op, requested, **args)
                except RuntimeError as error:
                    assert message in str(error), error
                else:
                    raise AssertionError(label + ' unexpectedly accepted by helper')
                checked.append(label)
            (Path(runtime)/'helper-probes.json').write_text(json.dumps(checked))

    ncu.Bridge = ProbeBridge
    ncu.serve(runtime, 'headless', 1280, 960, None)


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--supervise': supervise(sys.argv[2])
    else: run()
