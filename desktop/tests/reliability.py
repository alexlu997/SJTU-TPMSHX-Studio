"""Inject faults only into an isolated installation and new test-owned runs."""
from contextlib import contextmanager
import argparse
import hashlib
import os
import io
import json
from pathlib import Path
import struct
import subprocess
from time import monotonic
from uuid import uuid4

import h5py

from workspace_lab import Lab
from installed_checks import (HERE, REPORTS, children, install, kill_worker, post, processes,
                              wait, window)
from test_engine import check_job_inlets
from verify_kit import copy_stage, sha


class Desktop:
    def __init__(self, dest, *, suite=None):
        self.suite = suite
        self.lab = Lab(dest)
        self.app_root = dest
        self.v1 = self.lab.v1
        self.files = self.lab.files
        self.probe = None
        self.proc = None
        self.pids = set()

    def start(self, *, report=False):
        portfile = self.v1 / 'webview/EBWebView/DevToolsActivePort'
        previous = portfile.stat().st_mtime_ns if portfile.exists() else -1
        env = {**self.lab.env, 'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS': '--remote-debugging-port=0'}
        self.proc = subprocess.Popen([*self.lab.command], cwd=self.app_root, env=env)
        self.pids.add(self.proc.pid)
        self.run = wait(lambda: next((self.v1 / 'runs').glob('*-' + str(self.proc.pid)), None))
        wait(lambda: portfile.exists() and portfile.stat().st_mtime_ns != previous and portfile.stat().st_size > 0)
        port = portfile.read_text().splitlines()[0]
        wait(lambda: list((self.v1 / 'exchange').glob('*/session.lock')) and children(self.proc.pid))
        self.probe = subprocess.Popen(['node', str(HERE / 'probe_webview.mjs'), port], cwd=HERE,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf8')
        print('Test page:', self.probe.stdout.readline(), flush=True)
        self.js('''Object.assign(window,{
          q:s=>document.querySelector(s), text:s=>q(s)?.textContent||'',
          button:s=>[...document.querySelectorAll('button')].find(b=>b.textContent===s&&!b.disabled),
          rpc:(method,args)=>window.__TAURI_INTERNALS__.invoke(method,{generation:window.gen,...args}),
          edit:(e,v)=>{Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,String(v));e.dispatchEvent(new Event('input',{bubbles:true}))},
          click:s=>button(s).click(),
          grid:()=>[...document.querySelectorAll('.counts input')].map(x=>Number(x.value)),
          hit:(s,x,y)=>{let c=q(s),b=c.getBoundingClientRect();c.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:b.left+x*b.width,clientY:b.top+y*b.height}))},
          size:s=>{let c=q(s);return [devicePixelRatio,c.clientWidth,c.clientHeight,c.width,c.height]},
        });true''')
        self.until("q('[data-report]') && document.documentElement.dataset.workspaceId")
        if not report:
            self.js("q('[data-mode=workbench]').click()")
            self.until("q('.plan svg')")
        self.identify()
        self.worker = children(self.proc.pid)[0]
        self.pids.add(self.worker)
        print('Connected', self.proc.pid, self.worker, self.run.name, flush=True)

    def identify(self):
        session = self.js("rpc('connect',{}).then(s=>{window.gen=s.generation;return s})")
        self.lab.check(session)
        self.generation = session['generation']

    def js(self, expression):
        self.probe.stdin.write(json.dumps(expression)+'\n')
        self.probe.stdin.flush()
        result = json.loads(self.probe.stdout.readline())
        if 'error' in result:
            raise RuntimeError(result['error'])
        return result.get('data')

    def until(self, condition, timeout=20):
        try:
            wait(lambda: self.js('Boolean('+condition+')'), timeout)
        except TimeoutError:
            print('Timeout:', condition, self.js("[text('.status'),text('[role=alert]'),text('header'),text('footer')]") )
            raise

    def air(self):
        self.js("q('.project>button').click()")
        self.until("q('.menu button')")
        self.js("q('[data-template-id=air-3d]').click()")
        self.until("grid().join()==='17,17,17'&&q('.plan svg')")
        self.js("document.querySelectorAll('.counts input').forEach((e,i)=>edit(e,[48,24,24][i]))")
        self.until("text('footer').includes('48 × 24 × 24')&&button('开始计算')")

    def solve(self):
        self.js("click('开始计算')")
        self.until("(text('.status').includes('求解中')||text('.status').includes('计算中')||text('.status').includes('正在计算'))&&button('暂停')")
        jid = self.js("rpc('job',{action:'status'}).then(s=>s.id)")
        child = self.run / 'jobs' / jid
        pid = next(row['data']['child_pid'] for row in map(json.loads, (child/'events.jsonl').read_text().splitlines())
                   if row['type'] == 'control' and row['data'].get('action') == 'spawned')
        assert pid in children(self.proc.pid)
        self.pids.add(pid)
        return child, pid

    def stop(self, active=False):
        start = monotonic()
        assert post(wait(lambda: window(self.proc.pid)), 0x10, 0, 0)
        if active:
            confirm = wait(lambda: window(self.proc.pid, '关闭工作台'), 5)
            assert post(confirm, 0x111, 6, 0)
        assert self.proc.wait(timeout=15) == 0
        wait(lambda: not self.pids.intersection(processes()), 3)
        assert not any((self.v1 / 'exchange').iterdir())
        return {'closedPids':sorted(self.pids), 'ms':(monotonic()-start)*1000, 'confirmation':active}

    def cleanup(self):
        if self.probe:
            self.probe.stdin.close()
            try:
                self.probe.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.probe.kill()
                self.probe.wait()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)


def assert_error(ui, expression, expected):
    message = ui.js('('+expression+').then(()=>null,e=>String(e))')
    assert message and expected in message, (expected, message)
    return message


def probe_dpi(ui):
    rows = []
    for factor in [None, 1.5, 2, None]:
        if factor:
            ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(width=1300, height=760,
                                                                               deviceScaleFactor=factor, mobile=False)))
        else:
            ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
        ui.js("q('[data-view=\"+Z\"]').click()")
        ui.until("q('.surface canvas').width===Math.floor(q('.surface canvas').clientWidth*Math.min(devicePixelRatio,2))")
        size3 = ui.js("size('.surface canvas')")
        assert not factor or size3[0] == factor
        # The full-face ports locate the projected domain independently of legend clearance.
        ui.js('''{const s=size('.surface canvas'),port=face=>q(`[data-port=${face}] circle`),
          left=port('x_min').cx.baseVal.value,right=port('x_max').cx.baseVal.value,
          top=port('y_max').cy.baseVal.value,bottom=port('y_min').cy.baseVal.value;
          hit('.surface canvas',(left+(right-left)*19.5/48)/s[1],(bottom-(bottom-top)*14.5/24)/s[2])}''')
        ui.until("q('.readings h3 button')&&q('.scale .pointer')")
        xyz = ui.js("text('.readings')")
        assert ui.js("q('.pointer').dataset.kelvin===q('.reading').dataset.exact&&!q('.scene-frame .hint')")
        ui.js("q('.readings button').click()")
        ui.until("!q('.pointer,.reading,.readings button,.surface .probe:not([hidden])')")
        ui.js("click('二维')")
        ui.until("q('.plot canvas')?.hasAttribute('height')")
        # The plot and its backing store have separate ResizeObservers. Sample one settled frame.
        ui.js('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done(true))))')
        def plot_size():
            s = ui.js("size('.plot canvas')")
            return s if all(abs(s[i+2]-s[0]*s[i]) <= 2 for i in (1, 2)) else None
        size2 = wait(plot_size)
        ui.js("hit('.plot canvas',.47,.53)")
        ui.until("q('.hint button')")
        xy = ui.js("text('.hint')")
        assert ui.js("q('.pointer').dataset.kelvin===q('.reading').dataset.exact")
        rows.append(dict(factor=factor, xyz=xyz, xy=xy, size3=size3, size2=size2))
        print(rows[-1], flush=True)
        assert '单元索引（从 0 起）19，14，23' in xyz and '22，11，12' in xy, (xyz, xy)
        assert abs(size2[3]-size2[0]*size2[1])<=2 and abs(size2[4]-size2[0]*size2[2])<=2
        ui.js("click('三维')")
        ui.until("q('.scene[data-ready=true]')")
    return rows


@contextmanager
def peer_session(dest):
    engine = dest / 'engine'
    lab = Lab(dest)
    store = lab.v1 / 'tmp' / 'peer-jobs'
    env = {**lab.env, 'TM1_FIELD_EXCHANGE_ROOT': str(lab.v1 / 'exchange')}
    with subprocess.Popen([engine/'python/python.exe', '-B', 'main.py', 'worker', '--job-store', store], cwd=engine,
                          env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
        def rpc(seq, method, params):
            data = json.dumps(dict(jsonrpc='2.0', id=str(seq), method=method, params=params)).encode()
            peer.stdin.write(struct.pack('>I', len(data)) + data)
            peer.stdin.flush()
            length, = struct.unpack('>I', peer.stdout.read(4))
            reply = json.loads(peer.stdout.read(length))
            assert 'result' in reply, reply
            return reply['result']
        try:
            hello = rpc(1, 'protocol.hello', dict(client='tests', protocols=['tm1.protocol/1']))
            config = json.loads((engine / 'examples/cases/air_3d.json').read_text())
            mesh = rpc(2, 'geometry.export_lattice_mesh', dict(config=config, phase='S', detail='low'))
            path = lab.v1 / 'exchange' / hello['field_exchange_session'] / (mesh['resource_id']+'.bin')
            digest = sha(path)
            yield path.parent, peer.pid
            assert peer.poll() is None and sha(path) == digest
            assert rpc(3, 'result.release_block', {'resource_id': mesh['resource_id']})['released']
        finally:
            peer.stdin.close()
            assert peer.wait(timeout=15) == 0


def session_dir(ui, peer=None):
    sessions = [p for p in (ui.v1/'exchange').iterdir() if p != peer]
    assert len(sessions) == 1, sessions
    return sessions[0]


def reconnect(ui, peer, child=None):
    before = session_dir(ui, peer)
    history = ui.js("[...document.querySelectorAll('[data-job]')].map(b=>b.dataset.job)")
    form = ui.js("[grid(),text('.project'),[...document.querySelectorAll('.number input')].map(x=>x.value)]")
    kill_worker(ui.worker, ui.proc.pid, ui.app_root)
    ui.until("button('重新连接')")
    message = ui.js("text('[role=alert]')")
    assert ui.js("!q('[data-job]')")
    assert '计算服务已' in message and before.is_dir()
    if child:
        wait(lambda: child not in processes())
    orphan_files = sorted(p.name for p in before.iterdir())
    ui.js("click('重新连接')")
    ui.until("button('开始计算')&&q('.plan svg')")
    assert ui.js("[grid(),text('.project'),[...document.querySelectorAll('.number input')].map(x=>x.value)]") == form
    ui.js("click('Diamond')")
    ui.until("text('footer').includes('48 × 24 × 24')&&button('开始计算')&&q('.plan svg')")
    ui.js("click('Gyroid')")
    ui.until("text('footer').includes('48 × 24 × 24')&&button('开始计算')&&q('.plan svg')")
    old = ui.generation
    ui.identify()
    ui.worker, = children(ui.proc.pid)
    ui.run = max((ui.v1/'runs').glob('*-' + str(ui.proc.pid)), key=lambda p: p.stat().st_ctime_ns)
    ui.pids.add(ui.worker)
    assert ui.generation != old and not before.exists() and peer.is_dir()
    assert_error(ui, "rpc('job',{action:'status',generation:"+str(old)+"})", '断开')
    ui.until(f"document.querySelectorAll('[data-job]').length==={len(history)}")
    assert ui.js("[...document.querySelectorAll('[data-job]')].map(b=>b.dataset.job)") == history
    for job in history:
        for method, key in [('describe', 'id'), ('show_files', 'jobId')]:
            assert_error(ui, f"rpc('{method}',{{{key}:'{job}',generation:{old}}})", '断开')
            assert_error(ui, f"rpc('{method}',{{{key}:'{job}'}})", '本次会话')
    if history:
        item = ui.js("rpc('history_list',{visibility:'visible'}).then(x=>x.items.find(r=>r.state==='completed'))")
        assert item['job_id'] == history[0]
        ref = json.dumps(dict(jobId=history[0], rowVersion=item['row_version']))
        opened = ui.js(f"rpc('history_open',{ref})")
        d = ui.js("rpc('describe',{id:'"+history[0]+"'}).then(x=>x.descriptor)")
        assert d['result_id'] == opened['result_id'] and d['resource_id']+'.bin' not in orphan_files
        assert ui.js("rpc('fields',{id:'"+d['resource_id']+"',discard:false}).then(x=>x.byteLength)") == d['byte_length']
        assert not list(session_dir(ui, peer).glob('*.bin'))
    return dict(message=message, form=form, orphan=orphan_files, generation=ui.generation,
                worker=ui.worker, retired=history)


def check_precision(ui):
    ui.js("q('.project>button').click()")
    ui.until("q('.menu button')")
    ui.js("q('[data-template-id=shanghai-3d]').click()")
    ui.until("text('footer').includes('53 × 24 × 24')&&q('.plan > svg')")
    assert ui.js('''window.ta=q('[aria-label="A 侧入口温度"]');!!ta''')
    slot = "ta.nextElementSibling.getBoundingClientRect().toJSON()"
    before = ui.js(slot)
    assert before['width'] > 0 and ui.js("getComputedStyle(ta.nextElementSibling).visibility==='visible'")
    ui.js("ta.focus()")
    raw = ui.js('ta.value')
    assert raw == '422.0583382933427' and ui.js("getComputedStyle(ta.nextElementSibling).visibility==='hidden'")
    assert ui.js(slot) == before
    ui.js('ta.blur()')
    assert ui.js(slot) == before and ui.js("getComputedStyle(ta.nextElementSibling).visibility==='visible'")
    assert ui.js('[ta.value,ta.title,ta.nextElementSibling.textContent]') == [raw, f'完整值 {raw} K', '422.06']
    ui.js("ta.focus();edit(ta,'420.125');ta.blur()")
    ui.until("ta.value==='420.125'&&text('footer').includes('420.13')&&button('开始计算')")
    ui.js("click('还原预设')")
    ui.until(f"ta.value==='{raw}'&&button('开始计算')")
    return dict(raw=raw, compact=ui.js('ta.nextElementSibling.textContent'))


def check_reset_drawer(ui):
    ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(width=940, height=610,
                                                                       deviceScaleFactor=1, mobile=False)))
    ui.until("innerWidth===940&&q('.history-trigger')")
    ui.js("click('检查器')")
    ui.until("q('dialog:modal')&&grid().join()==='132,31,1'")
    ui.js("edit(q('.counts input'),86)")
    ui.until("text('footer').includes('86 × 31')&&button('开始计算')")
    x, y = ui.js('''(()=>{
      const b=button('还原预设'),h=b.closest('h3'),r=b.getBoundingClientRect(),a=h.getBoundingClientRect();
      if(h!==q('aside section h3')||h.firstChild.textContent!=='网格数量'||h.scrollWidth>h.clientWidth||
         r.left<a.left||r.right>a.right||r.top<a.top||r.bottom>a.bottom)return null;
      for(const x of [.1,.5,.9])for(const y of [.2,.5,.8])
        if(!b.contains(document.elementFromPoint(r.x+r.width*x,r.y+r.height*y)))return null;
      return [r.x+r.width/2,r.y+r.height/2]})()''')
    for event, buttons in [('mousePressed', 1), ('mouseReleased', 0)]:
        ui.js(dict(method='Input.dispatchMouseEvent', params=dict(type=event, x=x, y=y, button='left',
                                                                   buttons=buttons, clickCount=1)))
    ui.until("q('dialog:modal')&&document.activeElement===button('还原预设')&&grid().join()==='132,31,1'&&"
             "text('footer').includes('132 × 31')&&button('开始计算')")
    ui.js("click('Diamond')")
    ui.until("grid().join()==='175,40,1'&&button('开始计算')")
    ui.js("click('还原预设')")
    ui.until("grid().join()==='132,31,1'&&button('开始计算')")
    ui.js("q('[aria-label=收起面板]').click()")
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.until("!q('dialog')&&q('aside')")
    return dict(width=940, hit=[x, y], restored=ui.js('grid()'))


def check_bar(ui):
    row = ui.js("""(()=>{
      const bar=q('header'), height=48
      const rect=e=>{const b=e.getBoundingClientRect();return [b.x,b.y,b.width,b.height]}
      const logo=q('.app-identity b'), brand=logo.getBoundingClientRect()
      if(logo.textContent!=='SJTU-TPMSHX')throw Error('Brand text mismatch')
      if(innerWidth>=1120&&(logo.getClientRects().length!==1||
         brand.right>q('.mode-switch').getBoundingClientRect().left+.1||brand.height>30||
         logo.scrollWidth>logo.clientWidth+1))throw Error('Brand does not fit')
      if(innerWidth<1120&&logo.getClientRects().length!==0)throw Error('Brand should collapse below 1120px')
      const items=[...bar.children].filter(e=>e.offsetWidth>0)
      const bad=items.filter((e,i)=>{
        const r=e.getBoundingClientRect()
        return r.left<0||r.right>innerWidth||r.top<0||r.bottom>height||
          (i>0 && r.left<items[i-1].getBoundingClientRect().right-.1)
      })
      const clipped=[...bar.querySelectorAll('button,.status span,.case-name,.project strong')]
        .filter(e=>e.offsetWidth>0&&e.scrollWidth>e.clientWidth+1)
      return {width:innerWidth,height:bar.offsetHeight,overflow:bar.scrollWidth-bar.clientWidth,
        bad:[...bad,...clipped].map(e=>e.outerHTML.slice(0,140)),
        marks:['.brand','.app-identity b','[data-mode=report]','[data-mode=workbench]'].map(s=>rect(q(s)))}
    })()""")
    assert row['height'] == 48, row
    assert row['overflow'] == 0 and not row['bad'] and row['marks'][0][2:] == [28, 28], row
    return row


def check_columns(ui):
    row = ui.js("""(()=>{
      const w=s=>q(s)?.getBoundingClientRect().width||0
      const bad=[...document.querySelectorAll(
        'nav,.history,.run-title strong,.quantity,.run-badges,aside,.scroll,aside .row,aside h3,.editor-body,.edit-choice button,.scale'
      )].filter(e=>e.scrollWidth>e.clientWidth+1||(e.matches('.run-badges')&&e.lastChild.offsetTop!==e.firstChild.offsetTop))
      return {width:innerWidth,left:w('nav'),middle:w('article'),right:w('aside'),
        switchX:q('.mode-switch').getBoundingClientRect().left,scale:w('.scale'),
        clipped:bad.map(e=>[e.className,e.scrollWidth,e.clientWidth,e.textContent.slice(0,45)])}
    })()""")
    w = row['width']
    assert not row['clipped'], row
    if w >= 1120:
        assert abs(row['left'] - min(224, max(172, w*.11))) < .1, row
        assert abs(row['right'] - min(316, max(248, w*.12+100))) < .1, row
        assert row['left'] == row['switchX'] and abs(row['middle']+row['left']+row['right']+12-w) < .1, row
        if w >= 1600:
            assert row['middle'] >= .7*w, row
        elif w == 1300:
            assert .66*w <= row['middle'] <= .68*w, row
    return row


def check_drawers(ui):
    rows = []
    ui.js("click('等轴');click('剖切')")
    ui.until("q('.scene[data-mode=\"2\"][data-ready=true]')", 60)
    for width, height in ((940, 610), (1024, 610), (1040, 610), (1041, 610), (1119, 610), (1120, 610), (1161, 610), (1300, 760), (2560, 1369)):
        ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(width=width, height=height,
                                                                           deviceScaleFactor=1, mobile=False)))
        ui.until(f"innerWidth==={width}&&!!q('.history-trigger')==={str(width < 1120).lower()}")
        ui.js('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done(true))))')
        assert ui.js('''(()=>{const frame=q('.scene-frame').getBoundingClientRect(),
          boxes=['.clip-controls','.gizmo','.scale'].map(s=>q('.scene-frame '+s).getBoundingClientRect()),
          tick=getComputedStyle(q('.scale span'));
          return !q('.scene-frame .hint,.scale > div > div')&&boxes[2].width===76&&q('.scale > div').offsetWidth===13&&
            tick.color==='rgb(15, 23, 42)'&&tick.fontSize==='12.5px'&&tick.fontWeight==='600'&&
            tick.fontFamily.includes('Segoe UI')&&tick.fontVariantNumeric==='tabular-nums'&&
            q('.gizmo-dial').offsetWidth===88&&q('.gizmo-dial').offsetHeight===88&&
            Math.abs(boxes[0].bottom-frame.bottom+(frame.width<920?46:10))<1&&
            Math.abs(boxes[0].left+boxes[0].right-frame.left-frame.right)<1&&
            boxes.every((a,i)=>boxes.slice(i+1).every(b=>a.right<=b.left||a.left>=b.right||a.bottom<=b.top||a.top>=b.bottom))})()''')
        canvas = ui.js("size('.surface canvas')[1]")
        rows.append(dict(width=width, height=height, canvas=canvas, header=check_bar(ui), columns=check_columns(ui)))
        if width >= 1120:
            assert ui.js("!!q('nav')&&!!q('aside')&&!q('.drawer')")
            assert ui.js("[...document.querySelectorAll('nav,.history,aside,.scroll')].every(e=>e.scrollWidth<=e.clientWidth)")
            continue
        assert canvas >= 890 and ui.js("!q('nav')&&!q('aside')")
        ui.js("hit('.surface canvas',.5,.5)")
        ui.until("q('.scale .pointer')&&!q('aside')")
        for trigger, target in [('.history-trigger', '.setup'), ('.status button', '.verdict'),
                                ('header>button:last-child', '.verdict')]:
            ui.js(f"q('{trigger}').focus();q('{trigger}').click()")
            ui.until(f"q('dialog:modal')&&document.activeElement===q('{target}')")
            assert ui.js("!!q('nav')!==!!q('aside')")
            assert ui.js("[...document.querySelectorAll('dialog,nav,.history,aside,.scroll')].every(e=>e.scrollWidth<=e.clientWidth)")
            if trigger == '.status button':
                assert ui.js("q('.scale .pointer').dataset.kelvin===q('.reading').dataset.exact")
                ui.js("q('.readings h3 button').click()")
                ui.until("!q('.pointer,.reading,.readings button,.surface .probe:not([hidden])')")
            for event in ('keyDown', 'keyUp'):
                ui.js(dict(method='Input.dispatchKeyEvent', params=dict(type=event, key='Escape', code='Escape',
                                                                        windowsVirtualKeyCode=27)))
            ui.until(f"!q('.drawer')&&document.activeElement===q('{trigger}')")
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.js("click('外表面')")
    ui.until("q('.scene[data-mode=\"0\"][data-ready=true]')")
    return rows


def check_settings(ui):
    def key(name, code):
        for event in ('keyDown', 'keyUp'):
            ui.js(dict(method='Input.dispatchKeyEvent', params=dict(type=event, key=name, code=name,
                                                                    windowsVirtualKeyCode=code)))

    ui.js("q('.palette>button').click()")
    ui.until("document.activeElement===q('[aria-selected=true]')")
    for name, code, expected in [('End', 35, 'Inferno'), ('ArrowUp', 38, 'Plasma'), ('Home', 36, 'Turbo'),
                                 ('ArrowDown', 40, 'Coolwarm')]:
        key(name, code)
        ui.until(f"document.activeElement.dataset.colormap==='{expected}'")
    for expected in ['各相统一温标', '低', '中', '高', '跟随', '流体 A', '流体 B', '固体 S', '端口标注']:
        key('Tab', 9)
        assert ui.js("!!document.activeElement.closest('[role=dialog]')")
        assert ui.js("document.activeElement.textContent") == expected
    key('Home', 36)
    assert ui.js("document.activeElement.ariaLabel==='端口标注'&&q('.palette>button').dataset.colormap==='Coolwarm'")
    key('Escape', 27)
    ui.until("!q('[role=dialog]')&&document.activeElement===q('.palette>button')")
    ui.js("q('aside button').click()")
    ui.until("!q('aside')")
    ui.js("q('.status button').click()")
    ui.until("document.activeElement===q('.verdict')")
    assert ui.js("!q('.scene-frame .hint,.readings button')")


def pause_resume(ui):
    ui.js("edit(q('[aria-label=\"A 侧入口温度\"]'), 415.375)")
    ui.until("text('footer').includes('415.38')&&button('开始计算')")
    child, pid = ui.solve()
    setup_header = check_bar(ui)
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-activity=running]')&&q('[data-example]:disabled')")
    assert check_bar(ui)['marks'] == setup_header['marks']
    ui.js("q('[data-mode=workbench]').click()")
    ui.until("button('暂停')")
    assert ui.js("q('[data-run]').disabled&&q('aside section h3 button').disabled")
    assert_error(ui, "rpc('describe',{id:q('[data-run]').dataset.job})", '计算中')
    ui.js("click('暂停')")
    ui.until("button('恢复计算')", 45)
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-activity=paused]')&&q('[data-home-import]:disabled')")
    assert check_bar(ui)['marks'] == setup_header['marks']
    ui.js("q('[data-mode=workbench]').click()")
    ui.until("button('恢复计算')")
    assert ui.js("q('aside section h3 button').disabled")
    state = json.loads((child/'terminal.json').read_text())
    assert state['state'] == 'paused' and pid not in processes()
    checkpoint = Path(state['outputs']['checkpoint'])
    assert checkpoint.resolve().is_relative_to(ui.run.resolve()) and checkpoint.is_file()
    away = checkpoint.with_suffix('.hold')
    checkpoint.rename(away)
    try:
        ui.js("click('恢复计算')")
        ui.until("button('恢复计算')&&q('[role=alert]')")
        error = ui.js("text('[role=alert]')")
        assert ui.js("rpc('job',{action:'status'}).then(s=>s.state)") == 'paused'
    finally:
        away.rename(checkpoint)
    ui.js("q('[data-run]').click()")
    ui.until("q('.plot canvas')&&text('header').includes('已暂停')")
    ui.js("click('算例')")
    ui.until("button('恢复计算')&&grid().join()==='48,24,24'")
    ui.js("click('恢复计算')")
    ui.until("q('.scene[data-ready=true]')", 90)
    job = ui.js("rpc('job',{action:'status'})")
    assert job['state'] == 'completed' and job['id'] != child.name
    final = ui.run/'jobs'/job['id']
    output = json.loads((final/'terminal.json').read_text())['outputs']
    assert json.loads((final/'job.json').read_text())['route'] == 'run.resume'
    wire = ui.js("rpc('describe',{id:q('[data-run]').dataset.job})")
    ui.js("rpc('fields',{id:'" + wire['descriptor']['resource_id'] + "',discard:true}).then(()=>true)")
    check_job_inlets(child / 'job.json', wire['inletsK'])
    assert wire['inletsK'] == [415.375, 322.0]
    ui.js("click('晶格')")
    ui.until("q('.scene[data-ready=true][data-mode=\\\"1\\\"]')&&q('[data-triangles]')")
    tri = ui.js("q('[data-triangles]').dataset.triangles")
    check_settings(ui)
    ui.js("click('外表面')")
    ui.until("q('.scene[data-mode=\\\"0\\\"][data-ready=true]')")
    return dict(paused=child.name, pid=pid, checkpointBytes=checkpoint.stat().st_size, failed=error,
                resumed=job['id'], outputs=output, triangles=tri, inletsK=wire['inletsK'])


def warm_faults(ui, result):
    """Check cached exports after in-place changes. Restore each test file before the retry."""
    job = result['resumed']
    data, met = (Path(result['outputs'][k]) for k in ('result', 'metrics'))
    assert ui.run.resolve().is_relative_to(ui.v1 / 'runs')
    assert all(p.resolve().is_relative_to(ui.run.resolve()) and p.stat().st_nlink == 1 for p in (data, met))
    raw = data.read_bytes()
    meta = met.read_bytes()
    with h5py.File(data, 'r') as h:
        desc = h['descriptor'][()]
        tree = json.loads(desc)['mapping']
        id0 = tree['result_id']
        assert id0 == json.loads(meta)['source_result_id']
        p = tree['fields']['mapping']['P_report_A']['array']
        x = tree['grid']['mapping']['x_edges']['array']
        design = tree['metadata']['mapping']['design_fields']['mapping']['L_field_m']['array']
    assert raw.count(desc) == raw.count(id0.encode()) == 1
    other = ('1' if id0[0] != '1' else '2') + id0[1:]
    rpc = {'temperature': "rpc('describe',{id:'" + job + "'})"}
    for g in ('pressure', 'speed'):
        rpc[g] = "rpc('describe_group',{id:'" + job + "',resultId:'" + id0 + "',group:'" + g + "'})"
    keys = set()

    def exported(g):
        d = ui.js(rpc[g])
        if g == 'temperature':
            d = d['descriptor']
        key = d['resource_id']
        assert key not in keys and d['job_id'] == job and d['result_id'] == id0
        keys.add(key)
        f = session_dir(ui) / (key + '.bin')
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        cmd = 'fields' if g == 'temperature' else 'field_group'
        arr = ui.js(
            "rpc('"
            + cmd
            + "',{id:'"
            + key
            + "',discard:false}).then(async b=>[b.byteLength,Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',b)),u=>u.toString(16).padStart(2,'0')).join('')])"
        )
        assert arr == [d['byte_length'], digest] and not list(session_dir(ui).glob('*.bin')), arr
        return arr

    matches = {g: exported(g) for g in rpc}
    matrix = dict(digests=matches, job=job, result=id0, generation=ui.generation, cases=[])

    def image(mode):
        stream = io.BytesIO(raw)
        with h5py.File(stream, 'r+') as h:
            if mode == 'edge':
                h[x][1] = -1.0
            elif mode == 'id':
                h[p][0, 0, 0] = 123456.0
            elif mode == 'nan':
                h[p][0, 0, 0] = float('nan')
            else:
                del h[design]
                if mode == 'soft':
                    h[design] = h5py.SoftLink('/missing')
                if mode == 'external':
                    h[design] = h5py.ExternalLink('unused.h5', '/unused')
        v = stream.getvalue()
        assert v.count(desc) == 1
        if mode == 'id':
            v = v.replace(id0.encode(), other.encode())
            with h5py.File(io.BytesIO(v), 'r') as h:
                assert (
                    h[p][0, 0, 0] == 123456.0 and json.loads(h['descriptor'][()])['mapping']['result_id'] == other
                )
        return v

    def fingerprint(f):
        s = f.stat()
        return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]

    invalid = 'result.invalid'
    mismatch = 'result.identity_mismatch'
    for mode in ('id', 'json', 'edge', 'soft', 'external', 'removed', 'nan', 'metrics-json', 'metrics-id'):
        file = met if mode.startswith('metrics') else data
        orig_bytes = meta if file == met else raw
        if mode == 'metrics-json':
            bad = b'!' + meta[1:]
        elif mode == 'metrics-id':
            bad = meta.replace(id0.encode(), other.encode())
        elif mode == 'json':
            bad = raw.replace(desc, b'!' + desc[1:])
        else:
            bad = image(mode)
        assert bad != orig_bytes
        st = file.stat()
        fp = fingerprint(file)

        def put(v):
            with file.open('r+b') as stream:
                assert stream.write(v) == len(v)
                stream.truncate()
                stream.flush()
                os.fsync(stream.fileno())
            os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns))
            assert file.read_bytes() == v

        row = dict(mode=mode, original=fp, faults={})
        try:
            put(bad)
            now = fingerprint(file)
            row.update(sameStat=fp == now, changed=now)
            assert all(now[i] == fp[i] for i in (0, 1, 3, 4))
            assert fp == now or mode in ('external', 'soft', 'removed')
            for g in ('pressure',) if mode == 'nan' else rpc:
                code = mismatch if mode in ('id', 'metrics-id') else invalid
                if mode == 'metrics-json' and g == 'temperature':
                    code = '指标文件无效'
                row['faults'][g] = assert_error(ui, rpc[g], code)
                assert not list(session_dir(ui).glob('*.bin'))
        finally:
            put(orig_bytes)
            assert fingerprint(file) == fp and data.read_bytes() == raw and met.read_bytes() == meta
        assert all(exported(g) == matches[g] for g in rpc)
        assert ui.generation == ui.js("rpc('connect',{}).then(s=>s.generation)")
        row.update(retry='3 digests match, fresh handles', liveFiles=len(list(session_dir(ui).glob('*.bin'))))
        matrix['cases'].append(row)
    matrix['freshHandles'] = len(keys)
    assert len(keys) == 30
    (REPORTS / 'warm-faults.json').write_text(json.dumps(matrix, ensure_ascii=False, indent=2), encoding='utf-8')
    return len(matrix['cases'])


def faults(ui, result):
    job = result['resumed']
    data = Path(result['outputs']['result'])
    metrics = Path(result['outputs']['metrics'])
    assert all(p.resolve().is_relative_to(ui.run.resolve()) for p in (data, metrics))
    desc = "rpc('describe',{id:'"+job+"'})"
    original = json.loads(metrics.read_text(encoding='utf8'))
    mismatched = metrics.read_bytes().replace(original['source_result_id'].encode(), str(uuid4()).encode())
    outcomes = {}
    pressure = ("rpc('describe_group',{id:'" + job + "',resultId:'" + original['source_result_id']
                + "',group:'pressure'})")
    damaged = io.BytesIO(data.read_bytes())
    with h5py.File(damaged, 'r+') as result_file:
        fields = json.loads(result_file['descriptor'][()])['mapping']['fields']['mapping']
        result_file[fields['P_report_A']['array']][0, 0, 0] = float('nan')
    for name, file, bad, expected in [('hdf5', data, b'truncated', 'result.invalid'),
                                       ('pressure', data, damaged.getvalue(), 'result.invalid'),
                                       ('metrics', metrics, b'{', '指标文件无效'),
                                       ('identity', metrics, mismatched,
                                        'result.identity_mismatch')]:
        save = file.with_suffix('.hold')
        file.rename(save)
        try:
            file.write_bytes(bad)
            outcomes[name] = assert_error(ui, pressure if name == 'pressure' else desc, expected)
            if name == 'pressure':
                assert 'P_report_A' in outcomes[name]
        finally:
            save.replace(file)
        assert not list(session_dir(ui).glob('*.bin'))
    for kind in ('short', 'nan', 'valid'):
        info = ui.js(desc)['descriptor']
        assert info['result_id'] == original['source_result_id']
        key = info['resource_id']
        raw = session_dir(ui)/(key+'.bin')
        read = "rpc('fields',{id:'"+key+"',discard:false})"
        if kind == 'valid':
            outcomes['retryBytes'] = ui.js(read+'.then(a=>a.byteLength)')
            assert outcomes['retryBytes'] == info['byte_length']
        else:
            with raw.open('r+b') as f:
                if kind == 'short':
                    f.truncate(info['byte_length']-8)
                else:
                    f.seek(-8, 2)
                    f.write(struct.pack('<d', float('nan')))
            outcomes[kind] = assert_error(ui, read, '格式或身份不匹配')
        assert not raw.exists() and not list(session_dir(ui).glob('*.bin'))
    return outcomes


def shortcut(ui, name, code, *, ctrl=False):
    for event in ('keyDown', 'keyUp'):
        ui.js(dict(method='Input.dispatchKeyEvent',
                   params=dict(type=event, key=name, windowsVirtualKeyCode=code, modifiers=2 if ctrl else 0)))


def matrix(dest):
    report = {'dest': str(dest), 'passed': False}
    ui = Desktop(dest)
    try:
        ui.start()
        report['resetDrawer'] = check_reset_drawer(ui)
        ui.js("q('[data-edit=solver]').click()")
        ui.until("q('[data-apply]:disabled:not(.primary)')&&button('开始计算')&&!text('.edit-title').includes('未应用')")
        ui.js("q('[data-back]').focus()")
        shortcut(ui, 'Enter', 13, ctrl=True)
        ui.until("q('.plot canvas')")
        for i, q in enumerate(['pressure', 'speed', 'temperature']):
            shortcut(ui, '231'[i], ord('231'[i]))
            ui.until(f"q('[data-quantity={q}][aria-busy=false]')")
        report['hotkeys'] = ['Ctrl+Enter', '2', '3', '1']
        first = ui.js("q('[data-run]').dataset.job")
        ui.js("click('算例')")
        ui.until("q('.plan svg')")
        report['precision'] = check_precision(ui)
        ui.air()
        report['resume'] = pause_resume(ui)
        print('Resume:', report['resume'], flush=True)
        report['drawers'] = check_drawers(ui)
        report['dpi'] = probe_dpi(ui)
        report['faults'] = faults(ui, report['resume'])
        report['warmCases'] = warm_faults(ui, report['resume'])
        print(report['faults'], flush=True)
        saved = Path(report['resume']['outputs']['result'])
        checksum = sha(saved)
        ui.js("click('算例')")
        ui.until("button('开始计算')&&q('.plan svg')")
        with peer_session(dest) as (peer, pid):
            ui.pids.add(pid)
            descriptor = ui.js("rpc('describe',{id:'"+report['resume']['resumed']+"'})")['descriptor']
            assert (session_dir(ui, peer)/(descriptor['resource_id']+'.bin')).exists()
            report['crashIdle'] = reconnect(ui, peer)
            assert report['crashIdle']['retired'] == [report['resume']['resumed'], first]
            child, pid = ui.solve()
            report['crashRunning'] = reconnect(ui, peer, pid)
            print('Reconnect:', report['crashIdle'], report['crashRunning'], flush=True)
        assert sha(saved) == checksum
        report['savedSha256'] = checksum
        child, pid = ui.solve()
        assert ui.js("q('[data-stop]:not(.primary)').innerText==='停止计算'")
        ui.js("click('停止计算')")
        ui.until("q('[data-keep]')&&!q('[data-pause]')")
        check_bar(ui)
        ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(
            width=940, height=610, deviceScaleFactor=1, mobile=False)))
        ui.until("innerWidth===940&&q('.history-trigger')")
        report['stopNarrow'] = check_bar(ui)
        ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
        ui.until("innerWidth===1300")
        ui.js("click('继续运行')")
        ui.until("button('暂停')&&button('停止计算')")
        assert pid in processes()
        ui.js("click('停止计算')")
        ui.until("button('确认停止')")
        ui.js("click('确认停止')")
        ui.until("text('.status')==='已取消'")
        assert json.loads((child/'terminal.json').read_text())['state'] == 'cancelled' and pid not in processes()
        report['cancel'] = dict(job=child.name, pid=pid)
        report['close'] = ui.stop()
        ui.cleanup()
        ui = Desktop(dest)
        ui.start()
        ui.air()
        ui.solve()
        report['closeRunning'] = ui.stop(True)
        ui.cleanup()
        ui = Desktop(dest)
        ui.start()
        ui.air()
        ui.solve()
        tree = list(ui.pids)
        ui.proc.kill()
        ui.proc.wait(timeout=5)
        wait(lambda: not ui.pids.intersection(processes()), 5)
        orphan = session_dir(ui)
        ui.cleanup()
        ui = Desktop(dest)
        ui.start()
        assert not orphan.exists() and sha(saved) == checksum
        report['forceClose'] = dict(tree=tree, orphan=orphan.name, restart=ui.stop())
        report['passed'] = True
    finally:
        ui.cleanup()
        (REPORTS/'reliability.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf8')
    print('PASS', report['close'], report['closeRunning'], report['forceClose'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--stage-only', action='store_true')
    REPORTS.mkdir(exist_ok=True)
    matrix(copy_stage('免安装 可靠性') if parser.parse_args().stage_only else install('可靠性验收'))
