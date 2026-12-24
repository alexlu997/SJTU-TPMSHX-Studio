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
from case_roundtrip import capture, MESSAGE, filename_edit
from reliability import Desktop
from verify_kit import REPORTS, SOURCE, copy_stage, inventory
from workspace_checks import read_only, reject_busy

TITLE = 'TM1 · 录入 API Key'
READY = "q('[data-create]:enabled')&&!q('.rp-alert')"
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
        assert ui.js("q('.rp-composer textarea').disabled&&q('.rp-composer button').disabled")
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
    report['shots'].append(capture(ui, name))


def credentials(ui, report):
    assert ui.js("text('[data-settings=header]').includes('未配置')")
    shot(ui, report, '01-report-no-key-welcome')
    ui.js("q('[data-settings=welcome]').click()")
    ui.until("q('dialog[open]')")
    native(ui, None)
    assert not (ui.v1/'harness/profiles.json').exists()
    native(ui, INPUT)
    ui.until("q('[data-delete-key]')")
    path, = (ui.v1/'secrets').glob('*.dpapi')
    assert ui.js("text('[data-mask]')").endswith(INPUT[-4:])
    native(ui, OTHER)
    second, = (ui.v1/'secrets').glob('*.dpapi')
    assert path != second and ui.js("text('[data-mask]')").endswith(OTHER[-4:])
    ui.js("q('[data-delete-key]').click()")
    ui.until("q('[data-confirm-delete]')")
    ui.js("q('[data-confirm-delete]').click()")
    ui.until("!q('[data-delete-key]')&&!q('fieldset:disabled')")
    assert not second.exists()
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value==='deepseek-chat'")
    ui.js("q('[data-model]').value='deepseek-reasoner';q('[data-model]').dispatchEvent(new Event('change',{bubbles:true}))")
    native(ui, INPUT)
    ui.until("q('[data-delete-key]')")
    assert ui.js("text('[data-mask]')").endswith(INPUT[-4:])
    shot(ui, report, '02-report-provider-modal')
    ui.js("q('[data-provider=custom]').click()")
    ui.until("q('.rp-trust')&&q('[data-record-key]:disabled')")
    ui.js("""{const fields=q('fieldset').querySelectorAll('label input'); edit(fields[0],'model-test');
             edit(fields[1],'https://example.invalid/v1');fields[2].click()}""")
    ui.until("q('[data-record-key]:enabled')")
    native(ui, INPUT)
    ui.until("text('dialog [role=alert]').includes('独立密钥')")
    native(ui, OTHER)
    ui.until("q('[data-delete-key]')")
    ui.js("edit(q('fieldset').querySelectorAll('label input')[1],'https://example.invalid/v2')")
    ui.until("!q('[data-delete-key]')&&q('[data-record-key]:disabled')")
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value==='deepseek-reasoner'")
    ui.js("click('保存设置')")
    ui.until("!q('dialog')&&text('[data-settings=header]').includes('DeepSeek')")
    report['vault'] = ['native-owner', 'password-style', 'cancel', 'rotate', 'recycle', 'thinking',
                       'custom-consent', 'reuse-refused', 'prefix-change']
    audit(ui, report)


def create(ui, n):
    ui.js("q('[data-create]').click()")
    ui.until(READY+f"&&document.querySelectorAll('[data-thread]').length==={n}")
    return ui.js("q('.rp-selected').dataset.thread")


def threads(ui, report):
    ids = [create(ui, n) for n in range(1, 5)]
    assert len(set(ids)) == 4
    ui.js("q('.rp-selected [data-clear]').click()")
    ui.until("q('[data-confirm-clear]')")
    ui.js("q('[data-confirm-clear]').click()")
    ui.until(READY+"&&document.querySelectorAll('[data-thread]').length===3")
    assert not (ui.v1/'threads'/ids.pop()).exists()
    first = f"[data-thread='{ids[0]}']"
    ui.js(f'q("{first} .rp-select").click()')
    ui.until(f'q("{first}.rp-selected")')
    ui.js(f'q("{first} [data-visibility]").click()')
    ui.until(READY+f'&&!q("{first}")')
    ui.js("q('[data-hidden]').click()")
    ui.until(f'q("{first}")')
    ui.js(f'q("{first} [data-visibility]").click()')
    ui.until(READY+f'&&!q("{first}")')
    ui.js("q('[data-hidden]').click()")
    ui.until(f'q("{first}.rp-selected")')
    assert len((ui.v1/'threads'/ids[0]/'thread.jsonl').read_bytes().splitlines()) == 3
    shot(ui, report, '03-report-threads-configured')
    return ids


def switch(ui, mode):
    ui.js(f"q('[data-mode={mode}]').click()")
    ui.until(READY if mode == 'report' else f"({WORK})||q('.plot canvas')")


def smoke(ui, report):
    switch(ui, 'workbench')
    shot(ui, report, '04-workbench-switched')
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'421.075')""")
    ui.until("button('开始计算')&&q('.project b')")
    switch(ui, 'report')
    resize(ui, 940, 610)
    shot(ui, report, '05-report-narrow-940')
    switch(ui, 'workbench')
    ui.js("click('检查器')")
    ui.until("q('.drawer.right aside')")
    assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '421.075'
    ui.js("""q('[aria-label="收起面板"]').click()""")
    ui.until("!q('.drawer')")
    shot(ui, report, '06-workbench-narrow-940')
    ui.js("click('开始计算')")
    ui.until("q('.plot canvas')", 90)
    ui.js("click('压力')")
    ui.until("q('.physical')")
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


def history_state(v1):
    with sqlite3.connect((v1/'history.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
        data = db.execute('SELECT number,job_id,state,result_sha256 FROM attempts ORDER BY number').fetchall()
    db.close()
    return data


def faults(app, lab, ids, report):
    db = lab.v1/'threads.sqlite3'
    before = history_state(lab.v1)
    assert len(before) == 1 and before[0][2] == 'completed'
    db.rename(lab.files/'previous.db')
    ui = start(app)
    try:
        ui.until("document.querySelectorAll('[data-health=ok]').length===3")
        assert db.exists()
        ui.until("text('[data-settings=header]').includes('DeepSeek')")
        switch(ui, 'workbench')
        ui.until("q('[data-run]')")
        ui.js("q('[data-run]').click()")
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
        create(ui, 4)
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
            credentials(ui, report)
            ids = threads(ui, report)
            smoke(ui, report)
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
    report.update(scannedFiles=scanned, leaked=0, passed=True)
    (REPORTS/'report-shell.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('PASS', report)


if __name__ == '__main__':
    main()
