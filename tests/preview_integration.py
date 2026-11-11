"""Drive the real GTK preview inside a separate headless test host.

The only injected host input targets that disposable host, never the real desktop.
"""
import base64, concurrent.futures, json, os, select, signal, socket, subprocess, sys, time
from pathlib import Path
from mcp_client import ROOT, Client
sys.path.insert(0, str(ROOT / 'src'))
from ncu import read_session, request

out = ROOT / 'build/validation/preview'
out.mkdir(parents=True, exist_ok=True)
sessions = []
viewer = None
input_driver = None
clients = []
report = []

def start():
    s = Path(subprocess.check_output([str(ROOT/'ncu'), 'start', '--backend', 'headless', '--width', '1280', '--height', '900'], text=True).strip())
    sessions.append(s)
    return s

def wait(fn, description, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            result = fn()
            if result: return result
        except (FileNotFoundError, json.JSONDecodeError): pass
        if viewer is not None and viewer.poll() is not None:
            raise AssertionError(f'Preview exited: {viewer.returncode}; see {out}')
        time.sleep(.04)
    raise AssertionError('Timed out: ' + description)

def passed(message, **metrics):
    report.append(dict(test=message, **metrics))
    print('PASS:', message, metrics or '', flush=True)

def call(client, name, **args):
    r = client.call(name, args)
    assert not r.get('isError'), r
    return r

try:
    host, child = start(), start()
    request(child, dict(op='resize', width=1280, height=800))
    request(child, dict(op='launch', command=(['env','WAYLAND_DEBUG=client'] if os.getenv('NCU_TRACE_PREVIEW') else []) + ['/usr/bin/python3', str(ROOT/'tests/preview_fixture.py')]))
    wait(lambda: any(w['app_id']=='preview-target' for w in request(child,dict(op='status'))['windows']), 'fixture')
    hc, cc = Client(host), Client(child); clients += [hc,cc]
    stats_path = out / 'stats.json'
    def stats(): return json.loads(stats_path.read_text())
    def target(): return json.loads((child.parent/'preview-target.json').read_text())
    def hostcall(name, **args): return call(hc,name,app='ncu-preview',**args)
    def point(x,y):
        s=stats(); ox,oy,w,h=s['view']; scale=min(w/s['width'],h/s['height'])
        return round(ox+(w-s['width']*scale)/2+x*scale),round(oy+(h-s['height']*scale)/2+y*scale)
    def click(x,y,**args):
        x,y=point(x,y); return hostcall('click',x=x,y=y,**args)
    def launch_viewer(shm=False):
        stats_path.unlink(missing_ok=True)
        env=os.environ | read_session(host)['app_env'] | dict(GTK_A11Y='none', NCU_PREVIEW_STATS=str(stats_path))
        if os.getenv('NCU_TRACE_PREVIEW'): env['WAYLAND_DEBUG']='client'
        log=open(out/('shm.log' if shm else 'gpu.log'),'w')
        p=subprocess.Popen(['/usr/bin/python3', str(ROOT/'src/preview.py'), str(child), '--fullscreen'] + (['--shm'] if shm else []), env=env,stdout=log,stderr=subprocess.STDOUT)
        log.close()
        return p
    viewer=launch_viewer()
    wait(lambda: stats()['frames']>5,'GPU frames')
    first=stats(); time.sleep(3); last=stats()
    rate=(last['frames']-first['frames'])/(last['time']-first['time'])
    assert last['transport']=='dmabuf',last
    assert rate>15,(first,last,rate)
    assert last['allocations']<=3,last
    passed('Sustained DMA-BUF frames reuse at most three buffers',fps=round(rate,1))
    # Verify actual rendered colors, not just frame counters.
    from PIL import Image
    import io
    observed=hostcall('get_app_state')
    png=next(b['data'] for b in observed['content'] if b['type']=='image')
    image=Image.open(io.BytesIO(base64.b64decode(png))).convert('RGB')
    image.save(out/'viewer.png')
    for x,y,color in [(200,250,(255,0,0)),(900,250,(0,255,0)),(200,650,(0,0,255)),(900,650,(255,255,0))]:
        px,py=point(x,y)
        # The narrow animated white stripe can cross a sample; inspect nearby pixels.
        assert any(all(abs(a-b)<8 for a,b in zip(image.getpixel((px+dx,py)),color)) for dx in (-15,0,15)),(x,y,color)
    passed('GPU buffer color channels, orientation and scaling match the source')
    hostcall('press_key',key='F12')
    wait(lambda: stats()['armed'],'manual lease')
    assert request(child,dict(op='status'))['mode']=='manual'
    r=cc.call('press_key',dict(app='preview-target',key='x'))
    assert r.get('isError'),r
    click(200,78);hostcall('press_key',key='ctrl+a');hostcall('press_key',key='b')
    wait(lambda: target()['entry']=='b','forwarded key')
    click(200,40)
    wait(lambda: target()['clicks']==1,'forwarded click')
    passed('F12 takes control; real GTK mouse/keyboard events arrive; agent input is rejected')
    x,y=point(300,250); tx,ty=point(500,400)
    hostcall('drag',from_x=x,from_y=y,to_x=tx,to_y=ty,mouse_button='middle',modifiers=['shift'],duration_ms=250)
    hostcall('scroll',x=x,y=y,direction='down',pages=1)
    events=target()['events']
    assert any(e.get('button')==2 and 'BUTTON_PRESS' in e['type'] for e in events),events
    assert any(e.get('button')==2 and 'BUTTON_RELEASE' in e['type'] for e in events),events
    assert any('SCROLL' in e['type'] for e in events),events
    passed('Middle-button modifier drag and scrolling are forwarded')
    hostcall('press_key',key='F12')
    wait(lambda: stats()['mode']==1 and not stats()['armed'],'return to agent')
    call(cc,'get_app_state',app='preview-target')
    call(cc,'click',app='preview-target',x=200,y=78)
    call(cc,'type_text',app='preview-target',text='agent')
    wait(lambda: 'agent' in target()['entry'],'agent resumed')
    passed('Return to agent restores the agent keyboard map and input')
    # Take over while a real serialized agent drag is active. The viewer must
    # keep rendering, and revocation must release the old modifier/button.
    call(cc,'get_app_state',app='preview-target')
    with concurrent.futures.ThreadPoolExecutor() as pool:
        pending=pool.submit(cc.call,'drag',dict(app='preview-target',from_x=300,from_y=250,
            to_x=600,to_y=450,mouse_button='middle',modifiers=['shift'],duration_ms=5000))
        wait(lambda: request(child,dict(op='status'))['held_input']['buttons'],'agent drag')
        before=stats();time.sleep(1.2)
        wait(lambda: stats()['frames']>before['frames']+20,'render during agent action')
        hostcall('press_key',key='F12')
        assert pending.result(timeout=5).get('isError')
    wait(lambda: stats()['armed'],'manual after in-flight takeover')
    assert not request(child,dict(op='status'))['held_input']['buttons']
    passed('Viewer renders during agent actions; takeover cancels an in-flight modifier drag')
    # A newly mapped test-host application steals keyboard focus mid-drag.
    start_time=time.monotonic()
    x,y=point(300,250);tx,ty=point(500,400)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        pending=pool.submit(hc.call,'drag',dict(app='ncu-preview',from_x=x,from_y=y,to_x=tx,to_y=ty,
            mouse_button='middle',modifiers=['shift'],duration_ms=3000))
        wait(lambda: any(e['time']>start_time and e.get('button')==2 and e['type']=='GDK_BUTTON_PRESS'
             for e in target()['events']),'manual drag')
        request(host,dict(op='launch',command=['/usr/bin/python3',str(ROOT/'tests/gtk_fixture.py'),'preview-sentinel']))
        wait(lambda: not stats()['armed'],'focus-loss release')
        pending.result(timeout=5)
    events=[e for e in target()['events'] if e['time']>start_time]
    assert any(e.get('button')==2 and e['type']=='GDK_BUTTON_RELEASE' for e in events),events
    assert any(e.get('key')==65505 and e['type']=='GDK_KEY_RELEASE' for e in events),events
    assert request(child,dict(op='status'))['mode']=='manual'
    passed('Focus loss releases held middle button and Shift without resuming the agent')
    hostcall('get_app_state')
    wait(lambda: stats()['armed'],'manual resumes on refocus')
    assert request(child,dict(op='status'))['mode']=='manual'
    click(200,78)
    hostcall('press_key',key='ctrl+a')
    hostcall('press_key',key='r')
    wait(lambda: target()['entry']=='r','input after refocus')
    passed('Refocusing automatically restores human input without another takeover')
    hostcall('press_key',key='F12') # Explicitly return to agent.
    wait(lambda: stats()['mode']==1,'agent after focus test')
    for width,height,scale in [(960,640,1),(1280,800,2),(1280,800,1)]:
        request(child,dict(op='resize',width=width,height=height,scale=scale))
        wait(lambda: (stats()['width'],stats()['height'])==(width,height),'resize')
        before=stats()['frames'];wait(lambda: stats()['frames']>before+10,'frames after resize')
        assert stats()['transport']=='dmabuf',stats()
        if scale==2:
            hostcall('press_key',key='F12');wait(lambda: stats()['armed'],'scale-2 manual')
            count=target()['clicks'];click(200,80)
            wait(lambda: target()['clicks']==count+1,'scale-2 click')
            hostcall('press_key',key='F12');wait(lambda: stats()['mode']==1,'scale-2 resume')
    passed('Resize and scale changes rebuild buffers and keep rendering')
    # Validate application behavior through the actual viewer, including both
    # the host pointer lock and Blender's own relative-pointer constraint.
    request(child,dict(op='launch',command=['blender','--factory-startup','--python',str(ROOT/'tests/blender_fixture.py')]))
    def blender(): return json.loads((child.parent/'blender-state.json').read_text())
    wait(lambda: blender()['views'],'Blender startup',timeout=30)
    call(cc,'get_app_state',app='blender')
    call(cc,'click',app='blender',x=530,y=385)
    hostcall('get_app_state');hostcall('press_key',key='F12')
    wait(lambda: stats()['armed'],'Blender manual')
    for mods,metric in [([], 'rotation'), (['shift'],'location'), (['ctrl'],'distance')]:
        before=blender()['views'][0][metric]
        x,y=point(500,350);tx,ty=point(650,430)
        hostcall('drag',from_x=x,from_y=y,to_x=tx,to_y=ty,mouse_button='middle',modifiers=mods,duration_ms=350)
        wait(lambda: blender()['views'][0][metric]!=before,'Blender '+metric)
    passed('Manual preview drives Blender orbit, Shift-pan and Ctrl-zoom with pointer locks')
    # Raw button commands deliberately omit the absolute move that MCP click
    # normally injects. This reproduces orbit -> release -> click again in place.
    subprocess.run(['cc', '-std=c11', '-D_POSIX_C_SOURCE=200809L', '-Wall', '-Wextra',
        '-Wno-unused-parameter', '-I'+str(ROOT/'build/protocols'),
        str(ROOT/'tests/preview_input.c'), str(ROOT/'build/protocols/ncu-control-v1.c'),
        str(ROOT/'build/protocols/wlr-virtual-pointer-unstable-v1.c'),
        '-lwayland-client', '-lm', '-o', str(out/'preview-input')], check=True)
    def input_reply(expected):
        assert select.select([input_driver.stdout], [], [], 5)[0], 'Test input driver timed out'
        assert input_driver.stdout.readline().strip()==expected
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(read_session(host)['preview_socket'])
        input_driver=subprocess.Popen([str(out/'preview-input'), str(connection.fileno())],
            pass_fds=(connection.fileno(),), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    input_reply('ready')
    def raw(command):
        input_driver.stdin.write(command+'\n');input_driver.stdin.flush();input_reply('ok')
    x,y=point(500,350)
    raw('move 500 10 1280 900')
    wait(lambda: stats()['pointer_phase']==0,'leave picture resets absolute positioning')
    raw(f'move {x} {y} 1280 900')
    before=blender()['views'][0]['rotation']
    raw('button 274 1')
    wait(lambda: stats()['nested_locked'] and stats()['pointer_phase']==2,'application and host lock')
    raw('relative 90 45')
    wait(lambda: blender()['views'][0]['rotation']!=before,'raw orbit')
    raw('button 274 0')
    wait(lambda: not stats()['nested_locked'] and stats()['pointer_phase']==4,'cursor restoration')
    restored=stats()['lock_position']
    released_at=time.monotonic()
    wait(lambda: blender()['time']>released_at,'Blender post-release telemetry')
    rotation=blender()['views'][0]['rotation']
    for repeat in range(3):
        if repeat==1:
            # Emulate a host retaining its old absolute position despite the
            # restore hint. This is not physical relative movement.
            raw(f'move {x} {y} 1280 900')
        changes=stats()['lock_changes']
        raw('button 274 1')
        wait(lambda: stats()['lock_changes']>changes and stats()['nested_locked'],'repeat lock')
        position=stats()['lock_position']
        assert all(abs(a-b)<1 for a,b in zip(position,restored)),(restored,position)
        raw('button 274 0')
        wait(lambda: not stats()['nested_locked'] and stats()['pointer_phase']==4,'repeat restoration')
        released_at=time.monotonic()
        wait(lambda: blender()['time']>released_at,'repeat Blender telemetry')
        assert blender()['views'][0]['rotation']==rotation
    # The first real movement after restoration must also be continuous.
    raw('relative 12 6')
    raw('button 274 1')
    wait(lambda: stats()['nested_locked'],'lock after real movement')
    position=stats()['lock_position']
    s=stats(); preview_scale=min(s['view'][2]/s['width'], s['view'][3]/s['height'])
    expected=[restored[0]+12/preview_scale,restored[1]+6/preview_scale]
    assert all(abs(a-b)<1 for a,b in zip(position,expected)),(expected,position)
    raw('button 274 0')
    wait(lambda: not stats()['nested_locked'] and stats()['pointer_phase']==4,'final restoration')
    passed('Repeated middle clicks preserve restored cursor and rotation; subsequent motion stays continuous')
    # A newly mapped receiver takes child focus without changing the viewer's
    # restored relative-input phase. Observe the actual press coordinates rather
    # than inferring them from the final cursor after subsequent movement.
    batch_pid=request(child,dict(op='launch',command=['/usr/bin/python3',str(ROOT/'tests/preview_fixture.py'),'batch-target']))['pid']
    def batch_events():
        return json.loads((child.parent/'batch-target.json').read_text())['events']
    wait(lambda: any(w['app_id']=='batch-target' and w['active'] for w in request(child,dict(op='status'))['windows']), 'batch receiver focus')
    def button_since(began, kind):
        return next((e for e in batch_events() if e['time']>=began and e['type']==kind and e.get('button')==2), None)
    try:
        began=time.monotonic()
        raw('button 274 1')
        baseline=wait(lambda: button_since(began,'GDK_BUTTON_PRESS'),'reference press')
        raw('button 274 0')
        wait(lambda: button_since(began,'GDK_BUTTON_RELEASE'),'reference release')
        for same_time in (False, True):
            s=stats(); preview_scale=min(s['view'][2]/s['width'], s['view'][3]/s['height'])
            assert s['pointer_phase']==4,s
            if same_time:
                raw('freeze-time')
            began=time.monotonic()
            os.kill(viewer.pid,signal.SIGSTOP)
            try:
                raw('relative 12 6')
                raw('button 274 1')
                raw('relative 60 30')
                raw('button 274 0')
            finally:
                os.kill(viewer.pid,signal.SIGCONT)
                if same_time:
                    raw('live-time')
            press=wait(lambda: button_since(began,'GDK_BUTTON_PRESS'),'batched press')
            release=wait(lambda: button_since(began,'GDK_BUTTON_RELEASE'),'batched release')
            for event, delta in ((press,(12,6)),(release,(72,36))):
                expected=[baseline[axis]+distance/preview_scale for axis,distance in zip(('x','y'),delta)]
                actual=[event['x'],event['y']]
                assert all(abs(a-b)<1 for a,b in zip(actual,expected)),(same_time,event['type'],expected,actual)
            baseline=release
        passed('Batched relative motion preserves press/release positions, including identical timestamps')
    finally:
        os.kill(batch_pid,signal.SIGTERM)
    wait(lambda: any(w['app_id']=='blender' and w['active'] for w in request(child,dict(op='status'))['windows']), 'Blender focus after batch receiver')
    raw('button 274 1')
    wait(lambda: stats()['nested_locked'] and stats()['pointer_phase']==2,'lock before revocation')
    request(child,dict(op='mode',mode='agent'))
    wait(lambda: not stats()['armed'] and not stats()['nested_locked'] and stats()['pointer_phase']==0,
        'revocation clears both locks')
    raw('button 274 0')
    input_driver.stdin.close();input_driver.wait(timeout=5);input_driver=None
    request(host,dict(op='mode',mode='agent'))
    passed('Ownership revocation clears an active application and host pointer lock')
    wait(lambda: stats()['mode']==1,'Blender resume')
    call(cc,'get_app_state',app='preview-target')
    viewer.terminate();viewer.wait(timeout=3);viewer=None
    viewer=launch_viewer(True)
    wait(lambda: stats()['frames']>5,'shared-memory frames')
    first=stats();time.sleep(2);last=stats()
    assert last['transport']=='shm' and last['allocations']<=3,last
    assert last['frames']>first['frames']+15,(first,last)
    passed('Shared-memory fallback also streams reusable raw buffers')
    hostcall('get_app_state');hostcall('press_key',key='F12')
    wait(lambda: stats()['armed'],'manual before disconnect')
    start_time=time.monotonic()
    x,y=point(300,250);tx,ty=point(500,400)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        pending=pool.submit(hc.call,'drag',dict(app='ncu-preview',from_x=x,from_y=y,to_x=tx,to_y=ty,
            mouse_button='middle',modifiers=['shift'],duration_ms=2000))
        wait(lambda: any(e['time']>start_time and e.get('button')==2 and e['type']=='GDK_BUTTON_PRESS'
            for e in target()['events']),'held input before crash')
        viewer.kill();viewer.wait(timeout=3);viewer=None
        pending.result(timeout=5)
    events=[e for e in target()['events'] if e['time']>start_time]
    assert any(e.get('button')==2 and e['type']=='GDK_BUTTON_RELEASE' for e in events),events
    assert any(e.get('key')==65505 and e['type']=='GDK_KEY_RELEASE' for e in events),events
    assert request(child,dict(op='status'))['mode']=='manual'
    passed('Preview crash releases held input and leaves the session manual')
finally:
    if input_driver is not None:
        input_driver.terminate();input_driver.wait(timeout=3)
    if viewer is not None:
        viewer.terminate();viewer.wait(timeout=3)
    for c in clients: c.close()
    if os.getenv('NCU_TRACE_PREVIEW'):
        import shutil
        for log in child.parent.glob('app-*.log'): shutil.copy(log,out/log.name)
    for s in reversed(sessions): subprocess.run([str(ROOT/'ncu'),'stop','--session',str(s)],stdout=subprocess.DEVNULL)
    (out/'results.json').write_text(json.dumps(report,indent=2)+'\n')
