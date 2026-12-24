"""Verify the local-only report shell with synthetic credentials and isolated workspaces."""
import ctypes as ct
from ctypes import wintypes as wt
import json
import shutil
import sqlite3
from time import sleep
from uuid import uuid4

import installed_checks as win
from case_editor import resize
from case_roundtrip import capture, dialog, MESSAGE, filename_edit
from reliability import Desktop, check_bar, check_columns
from verify_kit import REPORTS, SOURCE, copy_stage, inventory
from workspace_checks import read_only, reject_busy

TITLE = 'TM1 · 录入 API Key'
READY = "q('[data-report][aria-busy=false]')&&!q('.rp-alert')&&(innerWidth<1120?q('[data-example]'):q('[data-create]:enabled'))"
WORK = "q('.plan svg')&&button('开始计算')"
LOCK = win.api(win.U, 'GetWindowLongW', ct.c_long, wt.HWND, ct.c_int)
INPUT = 'sk-test-sentinel-'+uuid4().hex
OTHER = 'sk-test-second-'+uuid4().hex
ENV = 'sk-test-env-'+uuid4().hex


def start(app):
    ui = Desktop(app, suite='')
    ui.lab.env.update(OPENAI_API_KEY=ENV, DEEPSEEK_API_KEY=ENV, TM1_EXAMPLE_KEY_TEST=ENV)
    try:
        ui.start(report=True)
        ui.until(READY)
        assert ui.js("q('.rp-composer textarea').disabled&&q('.rp-composer [aria-label=发送]').disabled&&!!q('[data-settings=model]:enabled')")
        ui.js("""{const original=window.fetch;window.records=[];
          window.fetch=async function(url,options){
            const observed=String(url).startsWith('http://ipc.localhost/report_')
            if(observed)records.push(typeof options.body==='string'?options.body:new TextDecoder().decode(options.body))
            const response=await original.call(this,url,options)
            if(observed)records.push(await response.clone().text())
            return response
          }}""")
        return ui
    except Exception:
        ui.cleanup()
        raise


def check_clean(data):
    for secret in (INPUT, OTHER, ENV):
        assert all(secret.encode(enc) not in data for enc in ('utf-8', 'utf-16-le'))


def audit(ui, report):
    ui.until("q('[data-settings=model]:enabled')&&records.length%2===0")
    result = ui.js("rpc('report_profiles',{action:'read'})")
    assert result['transport'] == [0, 0]
    ui.until('records.length>0&&records.length%2===0')
    snapshot = ui.js(r"""[document.documentElement.outerHTML,records,Array.from(document.querySelectorAll('input,textarea'),v=>v.value),
        performance.getEntriesByType('resource').map(r=>r.name).filter(s=>/^https?:/.test(s)&&!/^https?:\/\/(tauri|ipc)\.localhost\//.test(s))]""")
    assert snapshot[1] and len(snapshot[1]) % 2 == 0 and not snapshot[3]
    check_clean(json.dumps([result, snapshot], ensure_ascii=False).encode())
    report['audits'].append(dict(ipc=len(snapshot[1]), sessions=result['transport'][0],
                                 autoProxy=result['transport'][1], outsideResources=len(snapshot[3])))


def native(ui, value):
    ui.js("q('[data-record-key]').click()")
    hwnd = win.wait(lambda: win.window(ui.proc.pid, TITLE), 6)
    edit = win.wait(lambda: filename_edit(hwnd))
    assert LOCK(edit, -16) & 32 and not win.U.IsWindowEnabled(wt.HWND(win.window(ui.proc.pid)))
    if value:
        assert MESSAGE(edit, 12, 0, value)
        assert win.post(hwnd, 0x111, 1, 0)
    else:
        assert win.post(hwnd, 0x111, 2, 0)
    win.wait(lambda: not win.window(ui.proc.pid, TITLE))
    ui.until("q('[data-record-key]:enabled')")


def shot(ui, report, name):
    sleep(.3)
    layout = ui.js("""[document.documentElement,document.body,...document.querySelectorAll(
        '.rp-body,.rp-rail,.rp-modal,.rp-choices button,header,main,article,aside,nav,footer'
        )].filter(e=>e.scrollWidth>e.clientWidth+1||e.getBoundingClientRect().right>innerWidth+1
        ||e.getBoundingClientRect().bottom>innerHeight+1).map(e=>[e.className,e.scrollWidth,e.clientWidth])""")
    assert not layout, layout
    report['shots'].append(capture(ui, name, stationary=name.startswith('01-')))


def credentials(ui, report):
    assert ui.js("text('[data-settings=model]')==='连接模型'&&!q('header [data-settings]')")
    ui.js("q('[data-settings=model]').click()")
    ui.until("q('dialog[open]')")
    assert ui.js("!q('[data-base]')&&text('[data-record-key]')==='录入密钥并保存'")
    native(ui, None)
    assert not (ui.v1/'harness/profiles.json').exists()
    native(ui, INPUT)
    ui.until("q('[data-delete-key]')")
    path, = (ui.v1/'secrets').glob('*.dpapi')
    assert ui.js("text('[data-mask]')").endswith(INPUT[-4:])
    native(ui, OTHER)
    second, = (ui.v1/'secrets').glob('*.dpapi')
    assert path != second and ui.js("text('[data-mask]')").endswith(OTHER[-4:])
    height = ui.js("[q('.rp-modal').offsetHeight,q('.rp-key').offsetHeight]")
    ui.js("q('[data-delete-key]').click()")
    ui.until("q('[data-confirm-delete]')")
    assert ui.js("[q('.rp-modal').offsetHeight,q('.rp-key').offsetHeight]") == height
    ui.js("q('[data-confirm-delete]').click()")
    ui.until("!q('[data-delete-key]')&&!q('fieldset:disabled')")
    assert not second.exists()
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value==='deepseek-chat'")
    ui.js("q('[data-model]').value='deepseek-reasoner';q('[data-model]').dispatchEvent(new Event('change',{bubbles:true}))")
    native(ui, INPUT)
    ui.until("q('[data-delete-key]')")
    assert ui.js("text('[data-mask]')").endswith(INPUT[-4:])
    assert ui.js("text('.rp-actions .primary')==='保存'&&!q('[data-base]')")
    shot(ui, report, '03-report-modal-deepseek-1300')
    ui.js("q('[data-provider=custom]').click()")
    ui.until("q('.rp-trust')&&q('[data-record-key]:disabled')")
    ui.js("""{const fields=q('fieldset').querySelectorAll('label input'); edit(fields[0],'model-test');
             edit(fields[1],'https://example.invalid/v1');fields[2].click()}""")
    ui.until("q('[data-record-key]:enabled')")
    ui.js("""{const s=q('[data-proxy]'); s.value='explicit_https';s.dispatchEvent(new Event('change',{bubbles:true}))}""")
    ui.until("q('[data-address]')")
    ui.js("edit(q('[data-address]'),'127.0.0.1:7890')")
    shot(ui, report, '04-report-modal-custom-1300')
    native(ui, INPUT)
    ui.until("text('dialog [role=alert]').includes('独立密钥')")
    native(ui, OTHER)
    ui.until("q('[data-delete-key]')")
    ui.js("edit(q('fieldset').querySelectorAll('label input')[1],'https://example.invalid/v2')")
    ui.until("!q('[data-delete-key]')&&q('[data-record-key]:disabled')")
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value==='deepseek-reasoner'")
    ui.js("click('保存')")
    ui.until("!q('dialog')&&text('[data-settings=model]').includes('DeepSeek')")
    report['vault'] = ['native-owner', 'password-style', 'cancel', 'rotate', 'recycle', 'thinking',
                       'custom-consent', 'reuse-refused', 'prefix-change']
    audit(ui, report)


def create(ui, n):
    ui.js("q('[data-create]').click()")
    ui.until(READY+f"&&document.querySelectorAll('[data-thread]').length==={n}")
    return ui.js("q('.rp-selected').dataset.thread")


def menu(ui, selector):
    ui.js(f'q("{selector} .rp-more").click()')
    ui.until("q('.rp-menu')")
    assert ui.js("""(()=>{const r=q('.rp-menu').getBoundingClientRect()
      return r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=innerHeight})()""")


def threads(ui, report):
    ids = [create(ui, n) for n in range(1, 5)]
    assert len(set(ids)) == 4
    menu(ui, '.rp-selected')
    row = ui.js("q('.rp-selected').offsetHeight")
    ui.js("q('.rp-selected [data-clear]').click()")
    ui.until("q('[data-confirm-clear]')")
    assert ui.js("q('.rp-selected').offsetHeight") == row
    ui.js("q('[data-confirm-clear]').click()")
    ui.until(READY+"&&document.querySelectorAll('[data-thread]').length===3")
    assert not (ui.v1/'threads'/ids.pop()).exists()
    first = f"[data-thread='{ids[0]}']"
    ui.js(f'q("{first} .rp-select").click()')
    ui.until(f'q("{first}.rp-selected")')
    menu(ui, first)
    ui.js(f'q("{first} [data-visibility]").click()')
    ui.until(READY+f'&&!q("{first}")')
    ui.js("q('[data-hidden]').click()")
    ui.until(f'q("{first}")')
    menu(ui, first)
    ui.js(f'q("{first} [data-visibility]").click()')
    ui.until(READY+f'&&!q("{first}")')
    ui.js("q('[data-hidden]').click()")
    ui.until(f'q("{first}.rp-selected")')
    assert len((ui.v1/'threads'/ids[0]/'thread.jsonl').read_bytes().splitlines()) == 3
    assert ui.js("text('.rp-selected strong')==='未命名报告'&&!text('.rp-welcome').includes(q('.rp-selected').dataset.thread.slice(0,8))")
    return ids


def switch(ui, mode):
    ui.js(f"q('[data-mode={mode}]').click()")
    ui.until(READY if mode == 'report' else f"({WORK})||q('.plot canvas,.scene[data-ready=true]')")


def home(ui, report):
    hwnd = win.window(ui.proc.pid)
    assert win.U.SetWindowPos(wt.HWND(hwnd), wt.HWND(-1), 0, 0, 0, 0, 3)
    assert win.post(hwnd, 0x112, 0xf030, 0)
    ui.until("innerWidth===2560&&innerHeight===1369")
    win.wait(lambda: win.unobscured(ui.proc.pid))
    shot(ui, report, '01-report-home-2560')
    assert win.post(hwnd, 0x112, 0xf120, 0)
    ui.until("innerWidth===1300&&innerHeight===760")
    shot(ui, report, '02-report-home-1300')
    sizes = []
    for width in [940, 1024, 1040, 1041, 1119, 1120, 1161, 1300, 1600, 1680, 2560]:
        height = 610 if width < 1300 else 760 if width < 1680 else 1369
        ui.js(dict(method='Emulation.setDeviceMetricsOverride',
                   params=dict(width=width, height=height, deviceScaleFactor=1, mobile=False)))
        ui.until(f"innerWidth==={width}&&!!q('.history-trigger')==={str(width < 1120).lower()}")
        ui.js('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done(true))))')
        row = ui.js("""(()=>{
          const art=q('.example-art'), body=q('.rp-body'), main=q('.rp-welcome')
          const cards=[...document.querySelectorAll('[data-example]')]
          return {width:innerWidth,rail:q('.rp-rail')?.offsetWidth||0,main:main.offsetWidth,
            overflow:[body.scrollWidth-body.clientWidth,body.scrollHeight-body.clientHeight],
            fit:cards.every(e=>e.scrollWidth<=e.clientWidth&&e.lastChild.scrollWidth<=e.lastChild.clientWidth),
            cols:new Set(cards.map(e=>e.offsetLeft)).size,art:art.clientHeight,
            input:q('.rp-composer textarea').offsetHeight,heading:getComputedStyle(q('.rp-welcome h2')).fontSize}
        })()""")
        assert row['overflow'] == [0, 0] and row['fit'], row
        assert row['input'] >= (96 if width >= 1680 else 82)
        if width >= 1120:
            assert abs(row['rail'] - min(224, max(172, width*.11))) <= .5, row
        if width >= 1680:
            assert row['cols'] == 4 and 120 <= row['art'] <= 128
            assert row['heading'] == '32px' and (width < 2560 or row['main'] == 1160)
        elif width >= 1120:
            assert row['cols'] == 4 and 84 <= row['art'] <= 92
            assert row['heading'] == '26px' and row['main'] <= 860
        else:
            assert not row['rail'] and row['cols'] == 2
        row['header'] = check_bar(ui)
        switch(ui, 'workbench')
        bar = check_bar(ui)
        assert bar == row['header'], (row, bar)
        row['columns'] = check_columns(ui)
        switch(ui, 'report')
        sizes.append(row)
    report['layouts'] = sizes
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.until("innerWidth===1300")
    for tid, grid in [('air-2d', '121,28,1'), ('shanghai-3d', '53,24,24'),
                      ('air-3d', '17,17,17'), ('shanghai-2d', '132,31,1')]:
        ui.js(f"q('[data-example={tid}]').click()")
        ui.until(f"button('开始计算')&&grid().join()==='{grid}'&&!q('.project b')")
        switch(ui, 'report')
    report['examples'] = 4


def replacements(ui):
    switch(ui, 'report')
    ui.js("q('[data-example=air-3d]').click()")
    ui.until("q('.replace-case')&&text('.replace-case').includes('空气 3D')")
    ui.js("click('取消')")
    ui.until("button('开始计算')&&!q('.replace-case')")
    assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '421.075'
    switch(ui, 'report')
    dialog(ui, path=ui.app_root/'engine/examples/cases/air_2d.json', home=True)
    ui.until("text('.replace-case').includes('air_2d.json')")
    ui.js("click('取消')")
    ui.until("button('开始计算')&&!q('.replace-case')")
    assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '421.075'


def smoke(ui, report):
    switch(ui, 'workbench')
    shot(ui, report, '06-workbench-setup-1300')
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'421.075')""")
    ui.until("button('开始计算')&&q('.project b')")
    replacements(ui)
    report['dirtyCancel'] = ['template', 'import']
    switch(ui, 'report')
    resize(ui, 940, 610)
    ui.until("!q('.rp-rail')&&q('.history-trigger')")
    shot(ui, report, '08-report-narrow-940')
    ui.js("q('.history-trigger').click()")
    ui.until("q('.drawer[open] [data-create]:enabled')")
    menu(ui, '.rp-selected')
    ui.js(dict(method='Input.dispatchKeyEvent', params=dict(type='keyDown', key='Escape', windowsVirtualKeyCode=27)))
    ui.until("q('.drawer[open]')&&!q('.rp-menu')")
    ui.js("q('[aria-label=收起报告栏]').click()")
    ui.until("!q('.drawer')")
    switch(ui, 'workbench')
    ui.js("click('检查器')")
    ui.until("q('.drawer.right aside')")
    assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '421.075'
    ui.js("""q('[aria-label="收起面板"]').click()""")
    ui.until("!q('.drawer')")
    shot(ui, report, '09-workbench-narrow-940')
    ui.js("click('开始计算')")
    ui.until("q('.plot canvas')", 90)
    ui.js("click('压力')")
    ui.until("q('.physical')")
    report['result2d'] = []
    for entry in report['layouts']:
        width = entry['width']
        height = 610 if width < 1300 else 760 if width < 1680 else 1369
        ui.js(dict(method='Emulation.setDeviceMetricsOverride',
                   params=dict(width=width, height=height, deviceScaleFactor=1, mobile=False)))
        ui.until(f"innerWidth==={width}&&!!q('.history-trigger')==={str(width < 1120).lower()}&&q('.physical')")
        bar = check_bar(ui)
        assert bar == entry['header'], (bar, entry)
        columns = check_columns(ui)
        assert columns['scale'] == 96, columns
        report['result2d'].append(bar)
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.until("innerWidth===940")
    switch(ui, 'report')
    switch(ui, 'workbench')
    ui.until("q('.plot canvas')")
    switch(ui, 'report')
    audit(ui, report)
    win.kill_worker(ui.worker, ui.proc.pid, ui.app_root)
    ui.until("button('重新连接')")
    ui.js("click('重新连接')")
    ui.until(READY)
    old = ui.generation
    ui.identify()
    assert ui.generation != old
    ui.pids.update(win.children(ui.proc.pid))
    audit(ui, report)
    report.update(reconnect=True, draft=True, solved=True)


def switch_3d(ui, report):
    resize(ui, 1300, 760)
    ui.until(READY)
    dialog(ui, path=ui.app_root/'engine/examples/cases/air_2d.json', home=True)
    ui.until("q('.replace-case')")
    ui.js("click('替换草稿')")
    ui.until("button('开始计算')&&q('[data-grid-mode=manual]')&&grid().join()==='20,40,1'")
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'572.75')""")
    ui.until("button('开始计算')&&q('.project b')")
    switch(ui, 'report')
    ui.js("q('[data-example=air-3d]').click()")
    ui.until("q('.replace-case')")
    ui.js("click('替换草稿')")
    ui.until("button('开始计算')&&grid().join()==='17,17,17'&&!q('[data-grid-mode=manual]')")
    report['dirtyReplace'] = ['import', 'template']
    ui.js("""{const p=WebGL2RenderingContext.prototype
      window.live={};window.created={};window.contexts=new Set()
      for(const k of ['Buffer','Texture','VertexArray','Program']){
        const a=p['create'+k],b=p['delete'+k],set=new Set()
        live[k]=set;created[k]=0
        p['create'+k]=function(...args){contexts.add(this);const v=a.apply(this,args);if(v){set.add(v);created[k]++}return v}
        p['delete'+k]=function(v){set.delete(v);return b.call(this,v)}
      }
      window.mem=()=>Object.fromEntries(Object.entries(live).map(([k,v])=>[k,v.size]))
    }""")
    ui.js("click('开始计算')")
    rows = []
    for n in range(12):
        ui.until("q('.scene[data-ready=true] canvas')&&button('晶格')", 90)
        ui.js("click('晶格')")
        ui.until("q('.scene[data-ready=true][data-triangles]')")
        ui.until("q('.surface canvas')")
        sleep(.12)
        if not n:
            shot(ui, report, '07-workbench-3d-result-1300')
        row = ui.js("({active:mem(),triangles:q('.scene').dataset.triangles,phase:q('.scene').dataset.phase})")
        assert int(row['triangles']) > 0
        bar = check_bar(ui)
        switch(ui, 'report')
        ui.until("!q('canvas')")
        assert check_bar(ui) == bar
        row.update(ui.js("({idle:mem(),created:{...created},contexts:contexts.size})"))
        rows.append(row)
        assert row['idle'] == dict(Buffer=0, Texture=4, VertexArray=0, Program=0), row
        assert row['contexts'] == 1 and row['active']['Buffer'] > 0 and row['active']['Texture'] > 4
        assert (row['triangles'], row['phase']) == (rows[0]['triangles'], rows[0]['phase'])
        if n < 11:
            switch(ui, 'workbench')
    assert rows[-1]['created']['Buffer'] > rows[0]['created']['Buffer']
    report['mode3d'] = rows
    audit(ui, report)


def history_state(v1):
    with sqlite3.connect((v1/'history.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
        data = db.execute('SELECT number,job_id,state,result_sha256 FROM attempts ORDER BY number').fetchall()
    db.close()
    return data


def faults(app, lab, ids, report):
    db = lab.v1/'threads.sqlite3'
    before = history_state(lab.v1)
    assert len(before) == 2 and all(row[2] == 'completed' for row in before)
    db.rename(lab.files/'previous.db')
    ui = start(app)
    try:
        ui.until("document.querySelectorAll('[data-health=ok]').length===3")
        assert db.exists()
        ui.until("text('[data-settings=model]').includes('DeepSeek')")
        switch(ui, 'workbench')
        ui.until("q('[data-run]')")
        ui.js("q('[data-run=\\\"1\\\"]').click()")
        ui.until("q('.plot canvas')")
        switch(ui, 'report')
        audit(ui, report)
        ui.stop()
    finally:
        ui.cleanup()
    db.write_bytes(b'broken index')
    paths = [lab.v1/'threads'/i/'thread.jsonl' for i in ids]
    original = [p.read_bytes() for p in paths]
    damage = [original[0][:-3], b'broken\n', original[2].replace(b'"schema_version":1', b'"schema_version":99')]
    for p, data in zip(paths, damage, strict=True):
        p.write_bytes(data)
    ui = start(app)
    try:
        ui.until("q('[data-health=truncated]')&&q('[data-health=corrupt]')&&q('[data-health=newer]')")
        ui.js("q('[data-health=truncated] .rp-select').click()")
        ui.until("q('.rp-damaged')&&q('[data-settings=model]')")
        menu(ui, '[data-health=truncated]')
        assert ui.js("!q('[data-visibility],[data-clear]')&&text('.rp-menu').includes('只读')")
        ui.js("q('.rp-welcome h2').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}))")
        ui.until("!q('.rp-menu')")
        create(ui, 4)
        menu(ui, '.rp-selected')
        shot(ui, report, '05-report-rail-menu-1300')
        assert [p.read_bytes() for p in paths] == damage
        saved, = lab.v1.glob('threads-corrupt-*.sqlite3')
        assert saved.read_bytes() == b'broken index'
        audit(ui, report)
        ui.stop()
    finally:
        ui.cleanup()
    for p, data in zip(paths, original, strict=True):
        p.write_bytes(data)
    assert before == history_state(lab.v1)
    report.update(healthyRun=before[0][0], historyUnchanged=True,
                  faults=['truncated', 'corrupt', 'newer', 'missing index', 'corrupt index'])


def environment(app, lab, report):
    # Only instrument a disposable second copy. Collect two booleans, never values.
    probe = lab.root/'app-2'
    shutil.copytree(app, probe)
    launcher = probe/'engine/main.py'
    original = launcher.read_bytes()
    observe = '''import os, sys
from pathlib import Path
kind = "child" if "--job-child" in sys.argv else "worker"
forbidden = any(k.endswith("_API_KEY") or k.startswith("TM1_") and "KEY" in k for k in os.environ)
target = Path(__file__).resolve().parents[2]/"files"/(kind+".audit")
with target.open("a",encoding="ascii") as f:
    f.write("FAIL" if forbidden else "OK")
'''
    launcher.write_bytes(observe.encode('utf-8')+original)
    ui = start(probe)
    try:
        switch(ui, 'workbench')
        ui.js("click('开始计算')")
        ui.until("q('.plot canvas')", 90)
        ui.stop()
    finally:
        ui.cleanup()
        launcher.write_bytes(original)
    assert inventory(probe) == inventory(SOURCE)
    flags = [(lab.files/(kind+'.audit')).read_text(encoding='ascii') for kind in ('worker', 'child')]
    assert flags == ['OK', 'OK'], flags
    report['workerAndChild'] = flags


def main():
    REPORTS.mkdir(exist_ok=True, parents=True)
    app = copy_stage('本机报告 验收')
    report = dict(shots=[], audits=[])
    with read_only(app):
        ui = start(app)
        lab = ui.lab
        report['workspace'] = lab.identity
        try:
            reject_busy(ui, app)
            home(ui, report)
            credentials(ui, report)
            ids = threads(ui, report)
            smoke(ui, report)
            switch_3d(ui, report)
            ui.proc.kill()
            ui.proc.wait(timeout=10)
            win.wait(lambda: not ui.pids.intersection(win.processes()))
            report.update(readOnly=True, duplicateExit=3, killed=True)
        finally:
            ui.cleanup()
        faults(app, lab, ids, report)
    environment(app, lab, report)
    assert inventory(app) == inventory(SOURCE)
    assert not (lab.root/'local/TM1-Next').exists()
    scanned = 0
    for path in lab.root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            check_clean(path.read_bytes())
            scanned += 1
    assert len(report['shots']) == 9 and all(s['clear9'] for s in report['shots'])
    report.update(scannedFiles=scanned, leaked=0, passed=True)
    (REPORTS/'report-shell.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('PASS', report)


if __name__ == '__main__':
    main()
