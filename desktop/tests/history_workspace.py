"""Exercise cross-package history in one isolated desktop workspace."""
from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import json
import os
import shutil
from uuid import uuid4

import numpy as np

import installed_checks as win
from case_editor import READY, capture, dialog, entry, field, key as send_key, resize
from gas_cases import fixture, read, write
from gas_matrix import open_document, probe, wire
from reliability import Desktop, assert_error, session_dir
from tm1.file_io.result_io import load_result
from verify_kit import REPORTS, SOURCE, copy_stage, inventory, sha

CREATE = win.api(win.K, 'CreateFileW', wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID,
                 wt.DWORD, wt.DWORD, wt.HANDLE)
RESULT = "q('article .plot canvas[height],article .scene[data-ready=true]')&&button('结果目录')"
IDLE = "q('.history[aria-busy=false]')&&!q('nav .setup:disabled')"


@contextmanager
def denied(path):
    # Reject every read of this file while the second WebView starts.
    handle = CREATE(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ct.c_void_p(-1).value, (path, ct.get_last_error())
    try:
        yield
    finally:
        assert win.close(handle)


@contextmanager
def desktop(app):
    ui = Desktop(app)
    try:
        ui.start()
        yield ui
    finally:
        ui.cleanup()


def rpc(ui, method, **args):
    return ui.js(f"rpc('{method}',{json.dumps(args)})")


def ref(row):
    return dict(jobId=row['job_id'], rowVersion=row['row_version'])


def rows(ui, visibility='visible'):
    return rpc(ui, 'history_list', visibility=visibility, limit=100)['items']


def select(ui, n):
    ui.until(IDLE)
    ui.js(f"""q('[data-run="{n}"]').click()""")
    ui.until(RESULT+f"""&&q('[data-run="{n}"][aria-pressed=true]')""", 60)


def setup(ui):
    ui.js("click('算例')")
    ui.until(READY)


def solve(ui):
    ui.js("click('开始计算')")
    ui.until(RESULT+"||q('[role=alert]')", 120)
    assert not ui.js("text('[role=alert]')"), ui.js("text('[role=alert]')")
    job = ui.js("q('[data-run][aria-pressed=true]').dataset.job")
    doc = read(ui.run/'jobs'/job/'history.json')
    assert doc['job_id'] == job and doc['terminal_summary']['state'] == 'completed'
    return doc


def output(ui, doc):
    return ui.v1/'runs'/doc['session_id']/('run-'+doc['request_id'])


def mesh(ui, job, result, phase):
    request = dict(source='result', job_id=job, result_id=result, field=dict(A='Ta', B='Tb', S='Ts')[phase])
    d = rpc(ui, 'describe_mesh', request=request, phase=phase, detail='low')
    assert (d['job_id'], d['result_id'], d['phase'], d['field']) == (job, result, phase, request['field'])
    raw = ui.js("rpc('mesh_bytes',{id:'"+d['resource_id']+"',discard:false})"
                ".then(x=>crypto.subtle.digest('SHA-256',x))"
                ".then(x=>[...new Uint8Array(x)].map(v=>v.toString(16).padStart(2,'0')).join(''))")
    return raw


def check_result(ui, doc):
    job = doc['job_id']
    folder = output(ui, doc)
    saved = load_result(folder/'results.h5')
    case = read(folder/'run.json')['case_id']
    assert case == doc['terminal_summary']['case_id']
    assert saved.result_id == read(folder/'metrics.json')['source_result_id'] == doc['terminal_summary']['result_id']
    dim = saved.fields['Ta'].ndim
    meta = rpc(ui, 'describe', id=job)
    desc = meta['descriptor']
    assert desc['job_id'] == job and desc['result_id'] == saved.result_id
    uid = desc['resource_id']
    ui.js("rpc('fields',{id:'"+uid+"',discard:true}).then(()=>true)")
    unit = 'W/m' if dim == 2 else 'W'
    assert meta['inletsK'] == doc['inlets_k'] and meta['metrics']['Q']['unit'] == unit
    assert meta['metrics']['Q']['value'] == doc['terminal_summary']['q_value']
    assert meta['status'] == doc['terminal_summary']['design']
    assert meta['nuOnlyApplicability'] is doc['terminal_summary']['nu_only_applicability']
    nonuniform = []
    for axis in saved.grid['axis_order']:
        steps = np.diff(saved.grid[axis+'_edges'])
        if np.ptp(steps) > 1e-12:
            nonuniform.append(axis)
    return dict(job=job, case=case, result=saved.result_id, dim=dim, resource=uid, nonuniform=nonuniform,
                unit=unit, inlets=meta['inletsK'], pressure=[doc['config']['fluid_'+s]['P_in_Pa'] for s in 'AB'],
                hashes=wire(ui, saved, job), mesh={s:mesh(ui, job, saved.result_id, s) for s in 'ABS'} if dim == 3 else {})


def create(ui, report):
    docs = []
    for dim, pair in [(2, None), (2, 'sco2-water'), (3, 'co2-sco2'), (3, 'sco2-water')]:
        if pair:
            cfg = fixture(dim, pair, 'AB')
            path = ui.files/f'{dim}D {pair}.json'
            write(path, cfg)
            open_document(ui, path, cfg)
        doc = solve(ui)
        docs.append(doc)
        report['live'].append(check_result(ui, doc))
        print('Created', doc['number'], doc['job_id'], flush=True)
        setup(ui)
    assert any(x['nonuniform'] for x in report['live'])
    assert {x['config']['bc_A']['dir'] for x in docs[-2:]} == {4, 5}
    ui.air()
    job, _ = ui.solve()
    assert ui.js("[...document.querySelectorAll('.visibility')].every(b=>b.disabled)")
    assert_error(ui, "rpc('history_set_hidden',"+json.dumps(dict(**ref(rows(ui)[-1]), hidden=True))+")", '计算中')
    ui.js("click('暂停')")
    ui.until("button('恢复计算')", 60)
    assert read(job/'terminal.json')['state'] == 'paused'
    docs.append(read(job/'history.json'))
    ui.stop(True)
    return docs


def reopen(ui, docs, report):
    ui.until(IDLE+"&&document.querySelectorAll('[data-history-id]').length===5")
    assert not list(session_dir(ui).glob('*.bin'))
    assert ui.js("!q('.plot,.surface')&&document.querySelectorAll('[data-run]').length===4")
    print('Reopen', flush=True)
    for doc, live in zip(docs[:-1], report['live'], strict=True):
        row = rows(ui)[-doc['number']]
        assert row['job_id'] == doc['job_id'] and row['Q']['unit'] == live['unit']
        assert row['eligibility']['design'] == doc['terminal_summary']['design']
        assert row['nu_only_applicability'] is doc['terminal_summary']['nu_only_applicability'] is False
        assert not row['read_only'] and row['physics_label']
        assert row['calibration_summary'] == doc['terminal_summary']['calibration_evidence']['overall']
        assert_error(ui, "rpc('describe',{id:'"+doc['job_id']+"'})", '本次会话')
        assert_error(ui, "rpc('show_files',{jobId:'"+doc['job_id']+"'})", '本次会话')
        assert_error(ui, "rpc('history_open',"+json.dumps(dict(**ref(row), generation=ui.generation+1))+")", '断开')
        select(ui, doc['number'])
        if 'sco2' in (row['fluid_A'], row['fluid_B']):
            raw = read(output(ui, doc)/'metrics.json')['qualification']['design']
            assert 'model_scope' in raw['reasons'] and raw['requirements']['model_scope'] is None
            assert 'calibration_transfer' in raw['reasons']
            assert not row['nu_only_applicability'] and row['eligibility']['design'] == 'rejected'
            assert ui.js("text('.verdict h3')==='不可用于设计'&&text('aside .calibration').includes('实验标定外推')")
            report.setdefault('scopeRejected', []).append(row['number'])
        opened = rpc(ui, 'history_open', **ref(row))
        assert opened['calibration_evidence'] == doc['terminal_summary']['calibration_evidence']
        assert opened['config'] == doc['config'] and opened['resolved'] == doc['resolved']
        assert opened['grid']['actual_shape'] == row['actual_shape'] and opened['grid']['ports']
        assert all(k not in opened for k in ('output_dir', 'session_id', 'request_id'))
        assert str(ui.lab.root) not in json.dumps(opened, ensure_ascii=False).replace('\\\\', '\\')
        restored = check_result(ui, doc)
        assert restored['resource'] != live['resource']
        assert all(v == live[k] for k, v in restored.items() if k != 'resource')
        report['opened'].append(restored)
        if doc['number'] == 3:
            report['screenshots'].append(capture(ui, '01-reopened'))
        probe(ui, load_result(output(ui, doc)/'results.h5'), restored, [], False)
        setup(ui)
    ui.js("q('.history-row button:not([data-job])').click()")
    ui.until("button('继续计算 #5')&&button('载入参数到算例')")
    assert not ui.js("!!button('恢复计算')")
    setup(ui)


def faults(ui, docs, report):
    print('File failures and authorization', flush=True)
    row = rows(ui)[-3]
    folder = output(ui, docs[2])
    h5, metrics = folder/'results.h5', folder/'metrics.json'
    query = "rpc('history_open',"+json.dumps(ref(row))+")"
    job, rid = row['job_id'], docs[2]['terminal_summary']['result_id']
    desc = "rpc('describe',{id:'"+job+"'})"
    group = "rpc('describe_group',"+json.dumps(dict(id=job, resultId=rid, group='pressure'))+")"
    mesh_call = "rpc('describe_mesh',"+json.dumps(dict(
        request=dict(source='result', job_id=job, result_id=rid, field='Ts'), phase='S', detail='low'))+")"
    failures = report['faults'] = {}
    for key, fake in [('unknown', str(uuid4())), ('foreign', report['foreign']), ('bad-id', '../bad')]:
        req = "rpc('history_open',"+json.dumps(dict(jobId=fake, rowVersion=1))+")"
        failures[key] = assert_error(ui, req, '标识' if key == 'bad-id' else 'history.not_found')
    sentinel = ui.files/'外部哨兵'
    sentinel.mkdir()
    outside = sentinel/'results.h5'
    outside.write_bytes(b'external marker')
    original = sha(outside)
    for name, path, expected, authorized in [
            ('missing', h5, 'history.missing', None),
            ('short', h5, 'results.h5', None),
            ('json', metrics, 'metrics.json', None),
            ('identity', metrics, 'identity_mismatch', None),
            ('wrong-Q', metrics, 'metrics.json', None),
            ('link', h5, 'history.path_invalid', None),
            ('hard', h5, 'history.path_invalid', None),
            ('parent', folder, 'history.path_invalid', None),
            ('after-field', h5, 'results.h5', desc),
            ('after-group', metrics, 'metrics.json', group),
            ('after-mesh', folder, 'history.path_invalid', mesh_call)]:
        if authorized:
            ui.js(query)
        hold = path.with_suffix('.hold')
        if name == 'hard':
            os.link(path, ui.files/'hard-test')
        else:
            path.rename(hold)
        try:
            if name in ('parent', 'after-mesh'):
                path.symlink_to(sentinel, target_is_directory=True)
            if name == 'link':
                path.symlink_to(outside)
            if name in ('short', 'json', 'after-field', 'after-group'):
                path.write_bytes(b'{')
            if name in ('identity', 'wrong-Q'):
                doc = read(hold)
                if name == 'identity':
                    doc['source_result_id'] = str(uuid4())
                else:
                    doc['metrics']['Q']['value'] = -300
                write(path, doc)
            with denied(outside):
                failures[name] = assert_error(ui, authorized or query, expected)
                if name == 'missing':
                    select(ui, 1)
                    ui.js("""q('[data-run="3"]').click()""")
                    ui.until("button('重试')&&q('.history-detail [role=alert]')")
                    assert 'results.h5' in ui.js("text('.history-detail')")
                    assert ui.js("!q('.plot,.surface')&&!!button('载入参数到算例')&&!!button('隐藏')")
                    report['screenshots'].append(capture(ui, '02-missing'))
                    assert rpc(ui, 'history_parameters', **ref(row))['config'] == docs[2]['config']
                if name == 'parent':
                    select(ui, 1)
                    setup(ui)
        finally:
            if name == 'hard':
                # Keep both links to the fixture in the lab and restore a single-link copy.
                path.rename(ui.files/'hard-original')
                shutil.copyfile(ui.files/'hard-original', path)
            else:
                if path.is_symlink() or path.exists():
                    path.rename(ui.files/('fault-'+name))
                hold.rename(path)
        assert sha(outside) == original
        for cmd in [desc, group, mesh_call, "rpc('show_files',{jobId:'"+job+"'})"]:
            assert_error(ui, cmd, '本次会话')
        if name == 'missing':
            ui.js("click('重试')")
            ui.until(RESULT)
            setup(ui)
        ui.js(query)
        d = ui.js(desc)['descriptor']
        ui.js("rpc('fields',{id:'"+d['resource_id']+"',discard:true}).then(()=>true)")
        win.wait(lambda: not list(session_dir(ui).glob('*.bin')))
    report['sentinel'] = original


def drafts(ui, docs, report):
    print('Guard edits, disconnect and restore input snapshots', flush=True)
    select(ui, 1)
    ui.js("click('载入参数到算例')")
    ui.until(READY+"&&text('.grid-mode').includes('来自历史 #1')")
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'419.00500')""")
    ui.until(READY+"&&q('.project b')")
    raw = """[grid(),text('.grid-mode'),[...document.querySelectorAll('aside input')].map(e=>e.value)]"""
    original = ui.js(raw)
    assert '419.00500' in original[2]
    entry(ui, 'domain')
    field(ui, 'geometry.L_dom_m', '6e')
    assert ui.js("q('[data-apply]').disabled&&q('[data-run]').disabled")
    ui.js("q('[data-run]').click();q('[data-back]').click()")
    ui.until("q('[data-continue]')")
    ui.js("q('[data-continue]').click()")
    assert ui.js("""q('[data-field="geometry.L_dom_m"]').value""") == '6e'
    ui.js("q('[data-back]').click()")
    ui.until("q('[data-discard]')")
    ui.js("q('[data-discard]').click()")
    ui.until(READY)
    assert ui.js(raw) == original
    select(ui, 3)
    ui.js("click('载入参数到算例')")
    ui.until("text('.replace-case').includes('用历史 #3 的参数替换')")
    report['screenshots'].append(capture(ui, '03-replace'))
    ui.js("click('取消')")
    ui.until("document.activeElement===q('[data-load-case]')")
    setup(ui)
    assert ui.js(raw) == original
    select(ui, 3)
    ui.js("click('载入参数到算例')")
    ui.until("q('.replace-case')")
    row = rows(ui)[-3]
    changed = rpc(ui, 'history_set_hidden', **ref(row), hidden=True)['item']
    ui.js("click('替换草稿')")
    ui.until("text('.error').includes('history.conflict')")
    rpc(ui, 'history_set_hidden', **ref(changed), hidden=False)
    setup(ui)
    assert ui.js(raw) == original
    select(ui, 2)
    ui.js("click('载入参数到算例')")
    ui.until("q('.replace-case')")
    win.kill_worker(ui.worker, ui.proc.pid, ui.app_root)
    ui.until("button('重新连接')&&!q('.replace-case')")
    ui.js("click('重新连接')")
    ui.until(READY+"&&"+IDLE)
    ui.identify()
    ui.worker, = win.children(ui.proc.pid)
    ui.run = max((ui.v1/'runs').glob('*-'+str(ui.proc.pid)), key=lambda path: path.stat().st_ctime_ns)
    ui.pids.add(ui.worker)
    assert ui.js(raw) == original
    select(ui, 3)
    ui.js("click('载入参数到算例')")
    ui.until("q('.replace-case')")
    ui.js("click('替换草稿')")
    ui.until(READY+"&&text('.grid-mode').includes('来自历史 #3 · 原网格锁定')")
    cfg = docs[2]['config']
    report['screenshots'].append(capture(ui, '04-locked'))
    grid = [cfg['solver'][k] for k in ('Nx', 'Ny', 'Nz')]
    assert ui.js("grid()") == grid
    ui.js("click('Gyroid')")
    ui.until(READY+"&&q('[data-grid-mode=manual]')")
    assert ui.js("grid()") == grid
    ui.js("click('重算推荐')")
    ui.until(READY+"&&q('[data-grid-mode=auto]')")
    assert ui.js("grid()") != grid
    ui.js("click('还原历史参数')")
    ui.until(READY+"&&q('[data-grid-mode=manual]')")
    path = ui.files/'原网格.json'
    dialog(ui, True, path)
    assert read(path) == cfg
    open_document(ui, path, cfg)
    select(ui, 3)
    ui.js("click('载入参数到算例')")
    ui.until(READY+"&&text('.grid-mode').includes('来自历史 #3')")
    descendant = solve(ui)
    assert descendant['source']['kind'] == 'history' and descendant['source']['number'] == 3
    assert descendant['source']['job_id'] == docs[2]['job_id']
    assert descendant['source']['config_sha256'] == rpc(ui, 'history_parameters', **ref(rows(ui)[-3]))['config_sha256']
    assert descendant['number'] == 6 and descendant['config'] == cfg
    setup(ui)
    select(ui, 6)
    ui.js("click('载入参数到算例')")
    ui.until(READY+"&&text('.grid-mode').includes('来自历史 #6')")
    assert ui.js('grid()') == grid
    report['draft'] = dict(original=original, json=sha(path), child=descendant['job_id'], parent=3, new=6)


def toggle(ui, n):
    ui.until(IDLE)
    ui.js(f"""q('[data-run="{n}"]').closest('.history-row').querySelector('.visibility').click()""")
    ui.until(IDLE+f"""&&!q('[data-run="{n}"]')&&q('.history-undo')""")


def switch(ui):
    ui.until(IDLE)
    previous = ui.js("text('nav h3')")
    ui.js("q('.history-filter').click()")
    ui.until(IDLE+"&&text('nav h3')!=="+json.dumps(previous))


def pages(ui, report):
    print('Pagination and visibility', flush=True)
    select(ui, 3)
    ui.js("q('[data-view=\"+Z\"]').click();hit('.surface canvas',.48,.52)")
    ui.until("q('.reading')")
    vis = next((ui.v1/'runs').glob('*/jobs/'+rows(ui)[-3]['job_id']+'/visibility.json'))
    with denied(vis):
        ui.js("""q('[aria-label="隐藏 #3"]').click()""")
        ui.until("text('.error').includes('history.visibility_io')")
        assert ui.js("""!!q('[data-run="3"][aria-pressed=true]')&&!!q('.reading')""")
        assert not rows(ui)[-3]['hidden']
        report['hideFailure'] = ui.js("text('.error')")
    toggle(ui, 3)
    ui.until(READY+"&&!q('.reading')&&document.activeElement===q('.history-filter')")
    assert '来自历史 #6' in ui.js("text('.grid-mode')")
    ui.js("click('撤销')")
    ui.until(IDLE+"""&&q('[data-run="3"]')""")
    toggle(ui, 3)
    switch(ui)
    ui.until("text('nav h3').includes('已隐藏')")
    report['screenshots'].append(capture(ui, '05-hidden'))
    resize(ui, 940, 610)
    ui.js("q('.history-trigger').click()")
    ui.until("q('dialog:modal .visibility')")
    assert ui.js("[...document.querySelectorAll('.drawer,nav,.history,.history-row')].every(e=>e.scrollWidth<=e.clientWidth)")
    report['screenshots'].append(capture(ui, '06-drawer'))
    toggle(ui, 3)
    switch(ui)
    send_key(ui, 'Escape')
    ui.until("!q('.drawer')")
    resize(ui, 1300, 760)
    ui.until(IDLE)
    cfg = fixture(2, 'sco2-water')
    path = ui.files/'分页.json'
    write(path, cfg)
    open_document(ui, path, cfg)
    for n in range(7, 33):
        doc = solve(ui)
        assert doc['number'] == n
        setup(ui)
    assert ui.js("document.querySelectorAll('[data-history-id]').length") == 30
    ui.js("click('加载更多')")
    ui.until(IDLE+"&&document.querySelectorAll('[data-history-id]').length===32")
    entries = rows(ui)
    assert [x['number'] for x in entries] == list(range(32, 0, -1))
    ids = ui.js("[...document.querySelectorAll('[data-history-id]')].map(e=>e.dataset.historyId)")
    assert len(set(ids)) == 32 and ids == [x['job_id'] for x in entries]
    for item in entries:
        reply = rpc(ui, 'history_set_hidden', **ref(item), hidden=True)
        assert reply == rpc(ui, 'history_set_hidden', **ref(item), hidden=True)
    switch(ui)
    assert ui.js("text('nav h3 small')") == '32'
    switch(ui)
    assert ui.js("!q('[data-history-id]')&&text('nav h3 small')==='0'")
    assert solve(ui)['number'] == 33
    setup(ui)
    assert ui.js("text('nav h3 small')==='1'&&text('.history-filter small')==='32'")
    report['pages'] = dict(first=30, last=2, ids=ids, hidden=32, new=33)


def recover(app, report):
    print('Restart and rebuild', flush=True)
    with desktop(app) as ui:
        ui.until(IDLE)
        before = rows(ui, 'hidden')
        assert len(before) == 32 and rows(ui)[0]['number'] == 33
        select(ui, 33)
        rpc(ui, 'history_rebuild')
        assert_error(ui, "rpc('describe',{id:q('[data-run]').dataset.job})", '本次会话')
        ui.stop()
    db = ui.v1/'history.sqlite3'
    backup = db.with_suffix('.intact')
    db.rename(backup)
    corrupt = b'Invalid index fixture'
    db.write_bytes(corrupt)
    with desktop(app) as ui:
        ui.until("button('重建历史索引')")
        assert db.read_bytes() == corrupt and not ui.js("!!button('开始计算')")
        ui.js("click('重建历史索引')")
        ui.until(READY+"&&"+IDLE+"&&q('[data-run]')")
        assert any(p.read_bytes() == corrupt for p in db.parent.glob('history.sqlite3.backup-*'))
        after = rows(ui, 'hidden')
        keys = ['number', 'job_id', 'hidden', 'row_version', 'state']
        for a, b in zip(before, after, strict=True):
            assert all(a[k] == b[k] for k in keys), (a, b)
        assert rows(ui)[0]['number'] == 33 and len(after) == 32
        switch(ui)
        select(ui, 3)
        report['rebuilt'] = dict(visible=1, hidden=len(after), preserved=True, backup=sha(backup))
        ui.stop()


def main():
    REPORTS.mkdir(exist_ok=True)
    app = copy_stage('历史 共用工作区')
    other = app.with_name('app-2')
    shutil.copytree(app, other)
    assert inventory(other) == inventory(SOURCE)
    report = dict(live=[], opened=[], screenshots=[], workspace=str(app.parent), passed=False)
    try:
        with desktop(copy_stage('外部 UUID')) as foreign:
            report['foreign'] = solve(foreign)['job_id']
            foreign.stop()
        with desktop(app) as ui:
            docs = create(ui, report)
            files = [output(ui, doc)/'results.h5' for doc in docs[:-1]]
            files.append(output(ui, docs[-1])/'checkpoint.h5')
            digest = [sha(p) for p in files]
            metrics = output(ui, docs[0])/'metrics.json'
            before = sha(metrics)
            assert before == docs[0]['terminal_summary']['metrics_sha256']
            assert read(metrics)['qualification']['design']['status'] == 'rejected'
        with ExitStack() as handles:
            for path in files:
                handles.enter_context(denied(path))
            # Keep the service live after the exclusive startup check.
            second = Desktop(other, suite='history')
            try:
                second.start(report=True)
                second.js("""window.badgeSamples=[]
                  window.firstInlets=[]
                  window.observeBadges=new MutationObserver(()=>{
                    const inlets=[...document.querySelectorAll('[data-run]')]
                    if(inlets.length)firstInlets.push(inlets.map(b=>[...b.querySelectorAll('[data-inlet]')].map(x=>x.title)))
                    const badges=q('[data-run="1"] .run-badges')
                    if(badges)badgeSamples.push([badges.innerText,badges.querySelectorAll('.ok').length])
                  })
                  observeBadges.observe(document.body,{childList:true,subtree:true,attributes:true,characterData:true})
                  q('[data-mode=workbench]').click()""")
                second.until("q('.plan svg')")
                second.until(IDLE+"&&document.querySelectorAll('[data-history-id]').length===5")
                assert len(rows(second)) == 5 and not list(session_dir(second).glob('*.bin'))
                row = rows(second)[-1]
                assert row['number'] == 1 and row['nu_only_applicability'] is False
                assert row['eligibility'] == dict(physical='passed', applicability='failed', design='rejected')
                samples = second.js('observeBadges.disconnect();badgeSamples')
                assert samples and all(n == 1 and '适用范围未通过' in t and '已收敛' in t for t, n in samples), samples
                report['startupNu'] = dict(samples=samples, eligibility=row['eligibility'], metricsSHA256=before)
                samples = second.js('firstInlets')
                assert samples and all(len(scan) == 4 and all(len(t) == 2 and all(t) for t in scan)
                                       for scan in samples)
                for item in rows(second)[1:]:
                    doc = docs[item['number']-1]
                    for side in 'AB':
                        v = item['inlet_summary'][side]
                        inlet = doc['resolved']['fluid_'+side]
                        assert v['T_in_K'] == inlet['T_in_K'] and v['u_mps'] == inlet['u_mps']
                        assert v['mass_flow_kg_s'] == doc['config']['fluid_'+side]['mass_flow_kg_s']
                        assert v['control'] == ('mass' if v['mass_flow_kg_s'] is not None else 'velocity')
                report['firstInlets'] = samples[0]
                report['lockedOnStartup'] = len(files)
                handles.close()
                reopen(second, docs, report)
                faults(second, docs, report)
                drafts(second, docs, report)
                pages(second, report)
                second.stop()
            finally:
                second.cleanup()
        recover(app, report)
        assert digest == [sha(p) for p in files]
        assert sha(metrics) == before
        report['unchanged'] = digest
        report['passed'] = True
        print('PASS', flush=True)
    except Exception as exc:
        report['failure'] = repr(exc)
        raise
    finally:
        write(REPORTS/'history-workspace.json', report)


if __name__ == '__main__':
    main()
