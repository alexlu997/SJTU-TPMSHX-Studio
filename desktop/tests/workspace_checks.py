"""Exercise the release binary only in a new test-owned workspace."""
from contextlib import contextmanager
import json
import shutil
import sqlite3
import subprocess
from uuid import UUID, uuid4

import installed_checks as win
from case_roundtrip import capture
from reliability import Desktop
from test_engine import check_replay
from tests.python.worker.client import HELLO, Client
from tm1.applications.protocol.catalog import Catalog
from verify_kit import REPORTS, SOURCE, copy_stage, inventory, sha
from workspace_lab import Lab


@contextmanager
def read_only(app):
    # Deny writes on this new copy only. Restore its inherited ACL after the test.
    assert app.name == 'app' and app.parent.parent.name == 'sandbox'
    principal = '*' + subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh']).strip().split(b'"')[-2].decode()
    subprocess.run(['icacls', app, '/deny', principal+':(OI)(CI)(WD,AD,WEA,WA,DC,DE)'], check=True)
    try:
        for folder in (app, app/'engine'):
            try:
                with (folder/'forbidden').open('xb'):
                    raise AssertionError('unexpected write permission')
            except PermissionError:
                pass
        yield
    finally:
        subprocess.run(['icacls', app, '/remove:d', principal], check=True)


def reject_invalid(lab):
    exe = lab.command[0]
    env = lab.env.copy()
    env.pop('TM1_DESKTOP_TEST_NONCE')
    cases = [([exe], env), ([exe], lab.env), (lab.command, env), ([exe, '--self-check'], env),
             ([exe, '--benchmark'], env), ([exe, '--benchmark', '--job', lab.files/'unknown'], env),
             (lab.command, dict(lab.env, TM1_DESKTOP_TEST_NONCE=uuid4().hex)),
             ([exe, '--test-workspace', lab.root/'local/TM1-Next'], lab.env),
             ([*lab.command, '--unknown'], lab.env),
             ([*lab.command, '--benchmark', '--job', lab.files/'unknown'], lab.env)]
    marker = lab.root / '.tm1-lab'
    away = marker.with_suffix('.hold')
    for command, child_env in cases:
        assert subprocess.run(command, cwd=lab.app, env=child_env, timeout=8).returncode == 2
    marker.rename(away)
    try:
        for command, child_env in [(lab.command, lab.env), ([exe], env)]:
            assert subprocess.run(command, cwd=lab.app, env=child_env, timeout=8).returncode == 2
    finally:
        away.rename(marker)
    assert not lab.workspace.exists() and not (lab.root/'local/TM1-Next').exists()
    return len(cases)+2


def reject_busy(ui, other, dialog=False):
    lab = ui.lab
    cmd = [other/'TM1.exe', *lab.command[1:]]
    before = set((lab.v1/'runs').iterdir())
    if dialog:
        cmd.append('--test-dialog')
    with subprocess.Popen(cmd, cwd=other, env=lab.env) as proc:
        try:
            if dialog:
                hwnd = win.wait(lambda: win.window(proc.pid, 'TM1 工作区'), 6)
                text = 'TM1 已在使用此工作区。请返回已打开的窗口，或待其关闭后重试。'
                assert win.find(hwnd, None, 'Static', text) and not win.children(proc.pid)
                confirm = win.wait(lambda: win.find(hwnd, None, 'Button', None), 3)
                assert win.post(confirm, 0xF5, 0, 0)
            assert proc.wait(timeout=6) == 3
        finally:
            if proc.poll() is None:
                proc.kill()
    assert set((lab.v1/'runs').iterdir()) == before and ui.proc.poll() is None


def page_and_retry(lab, records):
    db = lab.v1/'history.sqlite3'
    with sqlite3.connect(db.as_uri()+'?mode=ro', uri=True) as conn:
        rows = conn.execute('SELECT number,job_id,request_id,session_id,state FROM attempts ORDER BY number').fetchall()
    conn.close()
    assert len(rows) == len(records) == 2
    for i, (number, job, request, session, state) in enumerate(rows):
        assert (number, job, request, session, state) == (i+1, records[i]['job_id'], records[i]['request_id'],
                                                         records[i]['session_id'], 'completed')
        assert str(UUID(job)) == job and str(UUID(request)) == request
        assert str(UUID(session[:36])) == session[:36]
        assert (lab.v1/'runs'/session/f'run-{request}/results.h5').is_file()
    assert all(rows[0][i] != rows[1][i] for i in range(4))
    assert records[0]['config'] == records[1]['config']
    engine = lab.app/'engine'
    sid = f'{uuid4()}-9999'
    store = lab.v1/'runs'/sid/'jobs'
    args = [engine/'python/python.exe', '-I', '-B', 'main.py', 'worker', '--job-store', store,
            '--desktop-workspace', lab.workspace, '--desktop-session', sid, '--desktop-engine-commit',
            (lab.app/'engine-commit.txt').read_text().strip()]
    env = dict(lab.env, TM1_FIELD_EXCHANGE_ROOT=str(lab.v1/'exchange'))
    with subprocess.Popen(args, cwd=engine, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            client = Client(proc, Catalog(desktop_history=True))
            assert 'job.submit' not in client.call('protocol.hello', HELLO)['operations']
            page = dict(visibility='visible', limit=1)
            first = client.call('history.list', page)
            last = client.call('history.list', dict(page, cursor=first['next_cursor']))
            assert first['total'] == last['total'] == 2 and last['next_cursor'] is None
            assert [p['items'][0]['number'] for p in (first, last)] == [2, 1]
            req = {key: records[0][key] for key in ('request_id', 'config', 'resolved', 'source')}
            replay = client.call('history.submit', dict(req, kind='full'))
            assert not replay['created'] and replay['job']['job_id'] == rows[0][1]
            req['source'] = {'kind': 'file', 'label': 'conflict.json'}
            error = client.response(client.send('history.submit', dict(req, kind='full')))['error']['data']['code']
            assert error == 'job.idempotency_conflict' and not list(store.glob('*/job.json'))
            return dict(rows=rows, pages=[2, 1], duplicateCreated=replay['created'], conflict=error)
        finally:
            proc.stdin.close()
            assert proc.wait(timeout=15) == 0


def main():
    REPORTS.mkdir(exist_ok=True)
    lab = Lab(copy_stage('双开 重启'))
    report = dict(rejected=reject_invalid(lab), workspace=lab.identity, path=str(lab.root))
    other = lab.root/'app-2'
    shutil.copytree(lab.app, other)
    records = []
    with read_only(lab.app):
        for index in range(2):
            ui = Desktop(lab.app, suite='workspace')
            try:
                ui.start()
                reject_busy(ui, lab.app)
                reject_busy(ui, other, dialog=index == 0)
                ui.js("q('.project>button').click()")
                ui.until("q('[data-template-id=air-3d]')")
                ui.js("q('[data-template-id=air-3d]').click()")
                ui.until("grid().join()==='17,17,17'&&button('开始计算')&&q('.plan svg')")
                ui.js("click('开始计算')")
                ui.until("q('.scene[data-ready=true]')", 60)
                job = ui.js("q('[data-run]').dataset.job")
                record = ui.run/'jobs'/job/'history.json'
                records.append(json.loads(record.read_text(encoding='utf8')))
                print('Recorded', records[-1]['number'], job, flush=True)
                if index == 1:
                    report['capture'] = capture(ui, 'c1-second-run')
                ui.stop()
            finally:
                ui.cleanup()
        report.update(page_and_retry(lab, records))
        win.measure(lab.app, 'c1-startup', [])
        win.measure(lab.app, 'c1-job', ['--job', record.with_name('job.json')])
        check_replay(record.with_name('job.json'), json.loads((REPORTS/'c1-job.json').read_text(encoding='utf8')))
        copy, = (lab.v1/'runs').glob('*/replay')
        for name in ['results.h5', 'metrics.json']:
            assert sha(copy/name) == sha(ui.run/records[-1]['idempotency_key']/name)
    assert inventory(lab.app) == inventory(other) == inventory(SOURCE)
    report.update(unchanged=True, busyExit=3, dialog=True, readOnly=True, passed=True)
    (REPORTS/'workspace.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    print('PASS', report)


if __name__ == '__main__':
    main()
