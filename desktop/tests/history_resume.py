"""Exercise same-build continuation in two independent, isolated WebView processes."""
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import json
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter

import installed_checks as win
from case_editor import READY, capture
from gas_cases import compare_job, fixture, read, write
from gas_matrix import clean, image, launch, open_document, wire
from history_workspace import IDLE, RESULT, output, ref, rows, rpc, setup
from reliability import Desktop, assert_error
from verify_kit import REPORTS, SOURCE, copy_stage, inventory, sha

FILES = ('checkpoint.h5', 'case.h5', 'run.json')
PAUSED = '已保存暂停点。关闭后可在相同构建的运行历史中继续，原文件必须保留。'
RUNNING = '正在计算。关闭将停止本次计算。需要稍后继续时，请先暂停并等待检查点保存。'
BUILD = '此暂停点来自另一构建。可用原参数重新计算。'
MISSING = '检查点或配套文件缺失。恢复文件后可重试。'
CHANGED = '检查点或配套文件已改变，无法继续原计算。'
TITLE = win.api(win.U, 'GetWindowTextW', ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)


@contextmanager
def session(app, report):
    ui = Desktop(app, suite='resume')
    try:
        ui.start()
        ui.until(IDLE)
        report['sessions'].append(dict(name=ui.run.name, app=app.name, worker=image(ui, ui.worker), path=ui.lab.env['PATH']))
        yield ui
    finally:
        ui.cleanup()


def prompt(ui, expected, report):
    assert win.post(win.window(ui.proc.pid), 0x10, 0, 0)
    dialog = win.wait(lambda: win.window(ui.proc.pid, '关闭工作台'), 5)
    texts = []
    item = None
    while item := win.find(dialog, item, 'Static', None):
        buf = ct.create_unicode_buffer(1024)
        if TITLE(item, buf, len(buf)):
            texts.append(buf.value)
    assert win.post(dialog, 0x111, 7, 0)
    win.wait(lambda: not win.window(ui.proc.pid, '关闭工作台'))
    assert expected in texts, texts
    report['prompts'].append(expected)


def row_for(ui, number):
    return next(x for x in rows(ui) if x['number'] == number)


def select_pause(ui, number, allowed=True):
    ui.until(IDLE)
    row = row_for(ui, number)
    assert row['state'] == 'paused'
    ui.js(f"""q('[data-history-id="{row["job_id"]}"] button').click()""")
    ui.until(f"button('继续计算 #{number}')" if allowed else "button('重试检查')")
    return row


def hashes(folder):
    return {name: sha(folder/name) for name in FILES}


def sealed(ui, job):
    doc = read(job/'history.json')
    output_dir = output(ui, doc)
    evidence = doc['terminal_summary']['checkpoint_meta']
    assert read(job/'terminal.json')['state'] == read(output_dir/'run.json')['state'] == 'paused'
    assert evidence and evidence['checkpoint_build'] == doc['build_fingerprint']['solver_build_id']
    saved = hashes(output_dir)
    for name, key in zip(FILES, ('checkpoint_sha256', 'case_sha256', 'run_sha256'), strict=True):
        assert evidence[key] == saved[name]
    return dict(job=doc['job_id'], root=doc['root_job_id'], number=doc['number'], attempt=doc['attempt_no'],
                request=doc['request_id'], folder=str(output_dir), hashes=saved, phase=evidence['checkpoint_phase'])


def check_parent(rec):
    assert hashes(Path(rec['folder'])) == rec['hashes']


def initial(ui, report):
    for dim in (2, 3):
        for pair, mass in [('air-water', ''), ('sco2-sco2', 'A'), ('co2-sco2', 'AB')]:
            cfg = fixture(dim, 'sco2-water' if pair == 'air-water' else pair, mass)
            if pair == 'air-water':
                cfg['fluid_A'].update(type='air', u_mps=8., P_in_Pa=2e5, T_in_K=371.125)
            name = f'{dim}d-{pair}'
            path = ui.files/(name+'.json')
            write(path, cfg)
            open_document(ui, path, cfg)
            row = dict(name=name, pair=pair, dim=dim, mass=mass, direction=cfg['bc_A']['dir'])
            report['cases'].append(row)
            job = launch(ui, row)
            ui.until("button('暂停')")
            ui.js("click('暂停')")
            ui.until("button('恢复计算')", 60)
            row['first'] = sealed(ui, job)
            assert row['first']['number'] == len(report['cases'])
            print('Paused', name, row['first']['phase'], flush=True)
            ui.js("click('返回草稿')")
            ui.until(READY)
            assert rpc(ui, 'history_resume_check', **ref(row_for(ui, len(report['cases']))))['allowed']
    assert {x['direction'] for x in report['cases'] if x['dim'] == 3} >= {4, 5}
    # Keep a longer solve for cancellation, process termination and a second pause.
    ui.air()
    ui.js("document.querySelectorAll('.counts input').forEach((e,i)=>edit(e,[128,36,36][i]))")
    ui.until("text('footer').includes('128 × 36 × 36')&&button('开始计算')")
    job, _ = ui.solve()
    prompt(ui, RUNNING, report)
    ui.js("click('暂停')")
    ui.until("button('恢复计算')", 60)
    report['retry'] = sealed(ui, job)
    ui.js("click('返回草稿')")
    ui.until(READY)
    job, _ = ui.solve()
    ui.js("click('暂停')")
    ui.until("button('恢复计算')", 60)
    report['chain'] = [sealed(ui, job)]
    prompt(ui, PAUSED, report)
    clean(ui)
    ui.stop(True)


@contextmanager
def modified(path, value):
    original = path.read_bytes()
    try:
        if value is None:
            path.rename(path.with_suffix('.held'))
        elif isinstance(value, bytes):
            path.write_bytes(value)
        else:
            write(path, value)
        yield
    finally:
        if value is None:
            path.with_suffix('.held').rename(path)
        else:
            path.write_bytes(original)
        assert path.read_bytes() == original


def compatibility(ui, report):
    parent = report['cases'][0]['first']
    number = parent['number']
    folder = Path(parent['folder'])
    job = folder.parent/'jobs'/parent['job']
    history = job/'history.json'
    row = select_pause(ui, number)
    report['screenshots'].append(capture(ui, '01-ready'))
    params = ref(row)
    start = len(rows(ui))
    prior = set((ui.run/'jobs').iterdir())

    def rejected(label, expected, key, *, photo=False):
        response = rpc(ui, 'history_resume_check', **params)
        assert not response['allowed'] and response['reason'] == expected, (label, response)
        assert key in response['mismatches'] and str(ui.lab.root) not in str(response), (label, response)
        assert_error(ui, "rpc('history_resume',"+json.dumps(params)+")", expected)
        candidate = rpc(ui, 'history_parameters', **params)
        assert candidate['config'] == read(history)['config']
        if photo:
            select_pause(ui, number, False)
            assert ui.js("!!button('载入参数到算例')&&!!button('隐藏')")
            report['screenshots'].append(capture(ui, label))
        report['denied'][label] = response['mismatches']

    for key in ('engine_commit', 'solver_build_id', 'fingerprint.missing'):
        doc = read(history)
        if key == 'fingerprint.missing':
            doc.pop('build_fingerprint')
        else:
            doc['build_fingerprint'][key] = '0'*40
        with modified(history, doc):
            rejected(key, BUILD, key, photo=key=='engine_commit')
            if key == 'engine_commit':
                ui.js("click('载入参数到算例')")
                ui.until(READY+"&&text('.grid-mode').includes('来自历史 #1')")
    for index in range(4):
        for key, suffix in (('abi_version', 'abi'), ('sha256', 'sha256')):
            doc = read(history)
            lib = doc['build_fingerprint']['libraries'][index]
            lib[key] = 0 if key == 'abi_version' else '0'*64
            label = 'library.'+lib['name']+'.'+suffix
            with modified(history, doc):
                rejected(label, BUILD, label)
    for key in ('checkpoint_build', 'dimension', 'model_refs', 'case_id', 'checkpoint_phase',
                'state_format', 'config_sha256', 'checkpoint_sha256', 'case_sha256', 'run_sha256'):
        doc = read(history)
        doc['terminal_summary']['checkpoint_meta'].pop(key)
        with modified(history, doc):
            rejected(key, BUILD if key == 'checkpoint_build' else CHANGED, key)
    terminal = read(job/'terminal.json')
    terminal['state'] = 'completed'
    with modified(job/'terminal.json', terminal):
        rejected('terminal', CHANGED, 'terminal.state')
    events = (job/'events.jsonl').read_bytes()
    with modified(job/'events.jsonl', events.replace(b'"paused"', b'"cancelled"')):
        rejected('lifecycle', CHANGED, 'lifecycle.state')
    for name, key in zip(FILES, ('checkpoint_sha256', 'case_sha256', 'run_sha256'), strict=True):
        path = folder/name
        with modified(path, b'bad'):
            rejected('broken-'+name, CHANGED, 'tampered.'+key, photo=name=='checkpoint.h5')
        with modified(path, None):
            rejected('absent-'+name, MISSING, 'missing.file')
    path = folder/'checkpoint.h5'
    with modified(path, (Path(report['cases'][1]['first']['folder'])/'checkpoint.h5').read_bytes()):
        rejected('replaced', CHANGED, 'tampered.checkpoint_sha256')
    assert set((ui.run/'jobs').iterdir()) == prior and len(rows(ui)) == start
    check_parent(parent)
    # Submit from a successful earlier check after removing an input.
    select_pause(ui, number)
    with modified(path, None):
        ui.js("click('继续计算 #1')")
        ui.until("button('重试检查')&&text('.history-detail').includes('恢复文件后可重试')")
        assert set((ui.run/'jobs').iterdir()) == prior
        report['screenshots'].append(capture(ui, '04-missing'))
    ui.js("click('重试检查')")
    ui.until("button('继续计算 #1')")
    setup(ui)
    print('Compatibility', len(report['denied']), flush=True)


def start_attempt(ui, parent, record):
    number = parent['number']
    row = select_pause(ui, number)
    assert row['job_id'] == parent['job']
    job = launch(ui, record, f'继续计算 #{number}')
    doc = read(job/'history.json')
    assert doc['parent_job_id'] == parent['job'] and doc['number'] == number
    assert doc['root_job_id'] == parent['root'] and doc['request_id'] != parent['request']
    assert doc['job_id'] == job.name != parent['job']
    assert Path(read(job/'job.json')['args']['checkpoint_file']) == Path(parent['folder'])/'checkpoint.h5'
    return job


def check_result(ui, job, parent, row):
    ui.until(RESULT+"||q('[role=alert]')", 180)
    assert not ui.js("text('[role=alert]')"), ui.js("text('[role=alert]')")
    assert read(job/'terminal.json')['state'] == 'completed'
    doc = read(job/'history.json')
    entry = row_for(ui, parent['number'])
    assert entry['job_id'] == job.name and entry['state'] == 'completed'
    assert doc['attempt_no'] == parent['attempt'] + 1
    assert rpc(ui, 'history_resume_check', **ref(entry))['mismatches'] == ['state']
    with sqlite3.connect(ui.v1/'history.sqlite3') as db:
        assert db.execute('SELECT current_job_id, last_paused_job_id FROM entries WHERE number=?',
                          (parent['number'],)).fetchone() == (job.name, None)
    assert ui.js("q('[data-run][aria-pressed=true]').dataset.job") == job.name
    check_parent(parent)
    folder = output(ui, doc)
    row.update(job=job.name, number=entry['number'], request=doc['request_id'], attempt=doc['attempt_no'],
               inlets=doc['inlets_k'], actual=entry['actual_shape'], output=str(folder))
    if 'pair' in row:
        saved = compare_job(folder, doc['resolved'], row, Path(parent['folder'])/'checkpoint.h5',
                            ui.files/'直接恢复'/row['name'])
        assert row['status']['converged']
        row['wire'] = wire(ui, saved, job.name)
        described = rpc(ui, 'describe', id=job.name)
        assert described['inletsK'] == row['inlets'] == [doc['config']['fluid_'+s]['T_in_K'] for s in 'AB']
        rpc(ui, 'fields', id=described['descriptor']['resource_id'], discard=True)
    check_parent(parent)
    clean(ui)


def retry_faults(ui, report):
    parent = report['retry']
    number = parent['number']
    for action in ['cancelled', 'failed', 'disconnect', 'kill']:
        entry = dict(action=action)
        report['faults'].append(entry)
        job = start_attempt(ui, parent, entry)
        if action == 'failed':
            # Reserve the child's fresh output name before the route can create it.
            out = Path(read(job/'job.json')['args']['output_dir'])
            assert out.parent == ui.run
            out.mkdir()
            marker = out/'sentinel'
            marker.write_bytes(b'preserve')
        ui.until("button('暂停')")
        if action == 'cancelled':
            ui.js("click('停止计算')")
            ui.until("q('[data-confirm-stop]')")
            ui.js("click('确认停止')")
        if action == 'kill':
            ui.proc.kill()
            ui.proc.wait(timeout=5)
            win.wait(lambda: not ui.pids.intersection(win.processes()), 10)
            check_parent(parent)
            return
        if action == 'disconnect':
            win.kill_worker(ui.worker, ui.proc.pid, ui.app_root)
            ui.until("button('重新连接')")
            ui.js("click('重新连接')")
            ui.until(READY+"&&"+IDLE)
            ui.identify()
            ui.worker, = win.children(ui.proc.pid)
            image(ui, ui.worker)
            ui.run = max((ui.v1/'runs').glob('*-'+str(ui.proc.pid)), key=lambda p: p.stat().st_ctime_ns)
            assert not list((ui.run/'jobs').glob('*/job.json'))
            select_pause(ui, number)
        else:
            ui.until(f"button('继续计算 #{number}')&&q('[role=alert]')", 60)
            entry['message'] = ui.js("text('[role=alert]')")
            assert read(job/'terminal.json')['state'] == action
            if action == 'failed':
                assert marker.read_bytes() == b'preserve'
        assert row_for(ui, number)['job_id'] == parent['job']
        check_parent(parent)
        setup(ui)
        print('Preserved parent after', action, flush=True)


def resume_all(ui, report):
    assert len(rows(ui)) == 8 and not list((ui.run/'jobs').glob('*/job.json'))
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'419.00500')""")
    ui.until(READY+"&&q('.project b')")
    form = "[text('.project'),grid(),[...document.querySelectorAll('aside input')].map(i=>i.value)]"
    report['draft'] = ui.js(form)
    for row in report['cases']:
        before = perf_counter()
        parent = row['first']
        job = start_attempt(ui, parent, row)
        check_result(ui, job, parent, row)
        row['elapsedIncludingReferencesMs'] = (perf_counter()-before)*1000
        if row['name']=='3d-co2-sco2':
            report['screenshots'].append(capture(ui, '05-completed'))
        setup(ui)
        assert ui.js(form) == report['draft']
        print('Equal', row['name'], row['digest'], flush=True)
    chain = report['chain']
    job = start_attempt(ui, chain[0], report)
    ui.until("button('暂停')")
    ui.js("click('暂停')")
    ui.until("button('继续计算 #8')", 90)
    chain.append(sealed(ui, job))
    assert chain[-1]['attempt'] == 2
    assert row_for(ui, 8)['job_id'] == job.name
    assert not rpc(ui, 'history_resume_check', jobId=chain[0]['job'], rowVersion=row_for(ui,8)['row_version'])['allowed']
    check_parent(chain[0])
    report['screenshots'].append(capture(ui, '06-second-pause'))
    prompt(ui, PAUSED, report)
    ui.stop(True)


def finish(ui, report):
    assert not list((ui.run/'jobs').glob('*/job.json'))
    chain = report['chain']
    final = {}
    job = start_attempt(ui, chain[1], final)
    check_result(ui, job, chain[1], final)
    check_parent(chain[0])
    assert final['attempt'] == 3
    chain.append(final)
    setup(ui)
    parent = report['retry']
    with sqlite3.connect(ui.v1/'history.sqlite3') as db:
        attempts = db.execute('SELECT attempt_no,state FROM attempts WHERE number=? ORDER BY attempt_no',
                              (parent['number'],)).fetchall()
        assert [x[1] for x in attempts] == ['paused','cancelled','failed','interrupted','interrupted'], attempts
    record = report['retryResult'] = dict(attempts=attempts)
    job = start_attempt(ui, parent, record)
    ui.until(RESULT, 150)
    assert row_for(ui, parent['number'])['job_id'] == job.name
    assert read(job/'history.json')['attempt_no'] == 6
    record.update(job=job.name, state=read(job/'terminal.json')['state'])
    assert record['state']=='completed'
    check_parent(parent)
    assert len(rows(ui)) == 8
    clean(ui)
    ui.stop()


def main():
    REPORTS.mkdir(exist_ok=True)
    app = copy_stage('暂停点 跨重启')
    other = app.with_name('app-2')
    shutil.copytree(app, other)
    assert inventory(other) == inventory(SOURCE)
    report = dict(passed=False, sessions=[], cases=[], screenshots=[], denied={}, faults=[], prompts=[], root=str(app.parent))
    try:
        with session(app, report) as ui:
            initial(ui, report)
        with session(other, report) as ui:
            assert not list((ui.run/'jobs').glob('*/job.json'))
            select_pause(ui, 1)
            ui.stop()  # An old selected pause does not trigger a close confirmation.
        with session(other, report) as ui:
            compatibility(ui, report)
            retry_faults(ui, report)
        with session(other, report) as ui:
            resume_all(ui, report)
        with session(app, report) as ui:
            finish(ui, report)
        report['passed'] = True
        print('PASS', flush=True)
    except Exception as exc:
        report['failure'] = repr(exc)
        raise
    finally:
        write(REPORTS/'history-resume.json', report)


if __name__ == '__main__':
    main()
