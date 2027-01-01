from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.history_store import (
    FINGERPRINT_FORMAT,
    HistoryStore,
    compare_build_fingerprints,
)
from tm1.applications.worker.job_store import compact, publish, utc_now
from tm1.file_io.output_lock import hold_lock

from .client import Client, HELLO, ROOT


def _fake_fp(commit: str = 'a' * 40, solver_build: str = 'build-1') -> dict:
    return {
        'format': FINGERPRINT_FORMAT,
        'engine_commit': commit,
        'solver_build_id': solver_build,
        'libraries': [
            {'name': n, 'abi_version': abi, 'sha256': f'{n}-sha', 'source_commit': commit}
            for n, abi in (('geometry', 5), ('preparation', 5), ('solver', 3), ('result', 3))
        ],
        'digest': f'{commit}:{solver_build}',
    }


def _fast_2d_config() -> dict:
    doc = json.loads((ROOT / 'examples/cases/air_2d.json').read_text(encoding='utf-8'))
    doc['solver']['Nx'] = 10
    doc['solver']['Ny'] = 6
    doc['solver']['Nz'] = 1
    return doc


def _hx_request():
    from .test_desktop_hx_matrix import cfg
    from tm1.applications.worker.query import preflight, preview_grid
    from tm1.preprocess.api import resolve_inlet_flow_config

    config = cfg(dim=2, layout='')
    raw = config.to_dict()
    resolved = resolve_inlet_flow_config(config).to_dict()
    evidence = preflight(resolved, hx=True)['calibration_evidence']
    grid = preview_grid(raw, hx=True)
    return dict(request_id=str(uuid4()), kind='full', config=raw, resolved=resolved,
                source=dict(kind='report', label='报告算例', id=str(uuid4())),
                grid_summary=dict(actual_shape=grid['actual_shape']),
                physics=dict(revision=4, resources_sha256=evidence['resources_sha256'],
                             evidence_sha256=evidence['overall']['evidence_sha256']))


@contextmanager
def _hx_terminal(workspace, *, pause=False, legacy=False, expected='completed'):
    """Run the child route and stop before the parent seals the submission."""
    from .test_desktop_hx_matrix import control
    from tm1.applications.recovery import full
    from tm1.applications.worker.history_store import collect_build_fingerprint
    from tm1.applications.worker.job_child import RouteContext
    from tm1.applications.worker.job_store import JobStore

    sid = f'{uuid4()}-1'
    fp = collect_build_fingerprint(SimpleNamespace(desktop_engine_commit='a' * 40, desktop_physics='hx-v1',
                                                   native_library=control().native_library))
    with ExitStack() as stack:
        store = HistoryStore(workspace, sid, fp, hx=True)
        stack.callback(store.close)
        root = store.session_dir(sid) / 'jobs'
        root.mkdir(parents=True)
        jobs = store.job_store = JobStore(root)
        stack.callback(jobs.close)
        service = SimpleNamespace(history=store, store=jobs, spawn=lambda _: None)
        request = _hx_request()
        job = jobs.get(store.submit(service, **request)['job']['job_id'])
        if expected == 'cancelled':
            job.event('state', dict(state='running', started_utc=utc_now()))
        with ExitStack() as locks:
            context = RouteContext(control(), lambda: pause, job.event, locks,
                                   runtime=None if legacy else job.runtime_update)
            outcome = full(job.record['args'], context)
        assert outcome['state'] == ('paused' if pause else expected), outcome
        publish(job.directory / 'terminal.json', outcome)
        job.settle(0)
        yield service, job, request


def _assert_pending(workspace, jid, *, result_bound=True):
    with closing(sqlite3.connect((workspace / 'v1/history.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        row, = db.execute('''SELECT a.state, e.state, e.check_status, e.check_reason, e.row_version,
                                    length(a.result_sha256) FROM attempts a JOIN entries e USING(number)
                             JOIN pending_seals p ON p.job_id=a.job_id WHERE a.job_id=?''', (jid,))
        assert row[:4] == ('completed', 'completed', 'verifying', 'seal_pending')
        assert row[5] == (64 if result_bound else None)
        return dict(job_id=jid, row_version=row[4])


@contextmanager
def _lock_file(path, share):
    import ctypes
    from tm1.applications.worker.history_store import _CreateFileW, _CloseHandle, _INVALID_HANDLE_VALUE

    handle = _CreateFileW(str(path), 0x80000000, share, None, 3, 0, None)
    assert handle not in (None, _INVALID_HANDLE_VALUE), ctypes.get_last_error()
    try:
        yield
    finally:
        assert _CloseHandle(handle)


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('share', [3, 0])
def test_locked_history_retries_on_restart(tmp_path, share):
    sid = f'{uuid4()}-1'
    request = _hx_request()
    with desktop_worker(tmp_path, sid, hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        jid = client.call('history.submit', request)['job']['job_id']
        path = tmp_path / 'v1/runs' / sid / 'jobs' / jid / 'history.json'
        initial = path.read_bytes()
        with _lock_file(path, share):
            job = client.wait_state(jid, {'completed', 'failed', 'interrupted'})
            assert job['state'] == 'completed' and 'calibration_evidence' not in job
            assert 'ready_age_ms' not in job['runtime']
            key = _assert_pending(tmp_path, jid)
            for op in ('history.open', 'history.report_facts'):
                assert client.response(client.send(op, key))['error']['data']['code'] == 'result.not_ready'
            assert 'error' in client.response(client.send('history.rebuild', {}))
            assert _assert_pending(tmp_path, jid) == key
        assert path.read_bytes() == initial
        client.call('sys.shutdown', {})
    with desktop_worker(tmp_path, f'{uuid4()}-2', hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        opened = client.call('history.open', key)
        facts = client.call('history.report_facts', key)
        sealed = path.read_bytes()
        summary = json.loads(sealed)['terminal_summary']
        assert summary['calibration_evidence'] == opened['calibration_evidence'] == facts['calibration_evidence']
        assert summary['calibration_evidence']['stage'] == 'solved'
        for field in ('result_id', 'result_sha256', 'metrics_sha256'):
            assert summary[field] == facts[field] == opened[field]
        assert not client.call('history.submit', request)['created']
        assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
        row, = client.call('history.list', dict(visibility='visible'))['items']
        assert row['state'] == 'completed' and row['check_status'] == 'ok'
        assert row['calibration_summary'] == summary['calibration_evidence']['overall']
        assert client.call('history.open', key) == opened
        assert client.call('history.report_facts', key) == facts
        assert path.read_bytes() == sealed


def _assert_unverified(store, key):
    from tm1.applications.worker.report_facts import report_facts

    row, = store.list_entries(visibility='visible')['items']
    assert row['check_status'] == 'verifying' and row['check_reason'] == 'seal_pending'
    assert set(row['Q'].values()) == set(row['eligibility'].values()) == {None}
    assert row['converged'] is None and not row['nu_only_applicability']
    with pytest.raises(ProtocolError) as err:
        store.open_result(**key)
    assert err.value.data['code'] == 'result.not_ready'
    with pytest.raises(ProtocolError) as err:
        report_facts(SimpleNamespace(history=store), **key)
    assert err.value.data['code'] == 'result.not_ready'
    with pytest.raises(ProtocolError) as err:
        store.rebuild()
    assert err.value.data['code'] == 'history.invalid'


@pytest.mark.parametrize('legacy,field,sync', [
    (False, 'Q', False), (True, 'Q', False), (True, 'qualification', False),
    (False, 'Q', True), (False, 'dP_A', True), (False, 'qualification', True),
])
def test_first_settlement_rejects_changed_metrics(tmp_path, legacy, field, sync):
    with _hx_terminal(tmp_path, legacy=legacy) as (service, job, _):
        build = service.history.build_fingerprint
        terminal = json.loads((job.directory / 'terminal.json').read_bytes())
        for role in ('metrics', 'result', 'run'):
            path = Path(job.values['outputs'][role])
            expected = None if legacy else hashlib.sha256(path.read_bytes()).hexdigest()
            assert terminal['summary'].get(role + '_sha256') == expected
        metrics = Path(job.values['outputs']['metrics'])
        record = json.loads(metrics.read_bytes())
        if field == 'qualification':
            record['qualification']['design']['requirements']['physical'] = False
        else:
            record['metrics'][field]['value'] += 12345
        publish(metrics, record)
        if sync:
            terminal['summary']['metrics_sha256'] = hashlib.sha256(metrics.read_bytes()).hexdigest()
            publish(job.directory / 'terminal.json', terminal)
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        _assert_unverified(store, _assert_pending(tmp_path, job.job_id))


@pytest.mark.parametrize('missing', ['run_sha256', 'result_sha256', 'metrics_sha256'])
def test_first_seal_rejects_partial_child_binding(tmp_path, missing):
    with _hx_terminal(tmp_path) as (service, job, _):
        build = service.history.build_fingerprint
        path = job.directory / 'terminal.json'
        record = json.loads(path.read_bytes())
        del record['summary'][missing]
        publish(path, record)
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        _assert_unverified(store, _assert_pending(tmp_path, job.job_id, result_bound=missing != 'result_sha256'))


@pytest.mark.parametrize('conflict', [True, False])
def test_recover_inferred_interruption_in_mixed_index(tmp_path, conflict):
    with _hx_terminal(tmp_path) as (service, first, _):
        service.history.on_job_settled(first)
    with _hx_terminal(tmp_path) as (service, job, _):
        store = service.history
        build = store.build_fingerprint
        store._mark_attempt_terminal(job.job_id, state='interrupted', error_code='worker.interrupted',
                                     error_message='Previous Worker ended before settlement.')
        stamp = '0' * 64 if conflict else job.values['summary']['result_sha256']
        store._db().execute('UPDATE attempts SET result_sha256=? WHERE job_id=?', (stamp, job.job_id))
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        latest, original = store.list_entries(visibility='visible')['items']
        assert original['state'] == 'completed' and original['job_id'] == first.job_id
        if conflict:
            assert latest['state'] == 'interrupted'
            with pytest.raises(ProtocolError):
                store.rebuild()
            assert 'terminal_summary' not in json.loads((job.directory / 'history.json').read_bytes())
        else:
            assert latest['state'] == 'completed' and latest['check_status'] == 'ok'
            assert store.rebuild()['entries'] == 2
            opened = store.open_result(job_id=job.job_id, row_version=latest['row_version'])
            assert opened['result_sha256'] == stamp


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('member,share', [('run', 0), ('run', 3), ('terminal', 0), ('terminal', 3), ('run', None)])
def test_publication_and_recovery_locks(tmp_path, monkeypatch, member, share):
    from tm1.applications import recovery
    from tm1.applications.worker.report_facts import report_facts

    write = recovery.write_text
    with ExitStack() as pins:
        def watch(path, text):
            write(path, text)
            if member == 'run' and path.name == 'run.json' and json.loads(text)['state'] == 'completed':
                if share is None:
                    publish(path, dict(json.loads(text), run_id=str(uuid4())))
                else:
                    pins.enter_context(_lock_file(path, share))

        monkeypatch.setattr(recovery, 'write_text', watch)
        with _hx_terminal(tmp_path) as (service, job, _):
            build = service.history.build_fingerprint
            assert job.state == 'completed'
        if member == 'terminal':
            pins.enter_context(_lock_file(job.directory / 'terminal.json', share))
            with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
                row, = store.list_entries(visibility='visible')['items']
                if share == 0:
                    assert row['state'] == 'lost' and row['check_status'] == 'verifying'
                    with pytest.raises(ProtocolError):
                        store.rebuild()
                else:
                    assert row['state'] == 'completed'
    with closing(HistoryStore(tmp_path, f'{uuid4()}-3', build, hx=True)) as store:
        if share is None:
            _assert_unverified(store, _assert_pending(tmp_path, job.job_id))
            return
        row, = store.list_entries(visibility='visible')['items']
        key = dict(job_id=job.job_id, row_version=row['row_version'])
        assert row['state'] == 'completed' and row['check_status'] == 'ok'
        facts = report_facts(SimpleNamespace(history=store), **key)
        assert store.open_result(**key)['item']['Q']['value'] == facts['metrics']['Q']['value']
        assert store.rebuild()['entries'] == 1


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('member', ['metrics', 'result', 'run'])
@pytest.mark.parametrize('legacy', [False, True])
def test_double_lock_preserves_evidence_and_fills_gaps(tmp_path, member, legacy):
    with _hx_terminal(tmp_path, legacy=legacy) as (service, job, _):
        build = service.history.build_fingerprint
        hist = job.directory / 'history.json'
        outputs = {k: Path(v) for k, v in job.values['outputs'].items()}
        q = json.loads(outputs['metrics'].read_bytes())['metrics']['Q']['value']
    with _lock_file(hist, 3):
        with _lock_file(outputs[member], 0), closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
            key = _assert_pending(tmp_path, job.job_id, result_bound=not (legacy and member == 'result'))
            pending = store._db().execute('SELECT summary_json FROM pending_seals').fetchone()[0]
        # Test the child binding or a digest that the old worker could read under the lock.
        changed = outputs[member if not legacy else ('result' if member == 'metrics' else 'metrics')]
        original = changed.read_bytes()
        changed.write_bytes(original + b' ')
    with closing(HistoryStore(tmp_path, f'{uuid4()}-3', build, hx=True)) as store:
        _assert_unverified(store, key)
        assert store._db().execute('SELECT summary_json FROM pending_seals').fetchone()[0] == pending
        assert 'terminal_summary' not in json.loads(hist.read_bytes())
    changed.write_bytes(original)
    with desktop_worker(tmp_path, f'{uuid4()}-4', hx=True, engine_commit='a' * 40) as (client, _):
        client.call('protocol.hello', HELLO)
        opened = client.call('history.open', key)
        facts = client.call('history.report_facts', key)
        assert opened['item']['state'] == 'completed' and opened['item']['check_status'] == 'ok'
        assert opened['item']['Q']['value'] == facts['metrics']['Q']['value'] == q
        summary = json.loads(hist.read_bytes())['terminal_summary']
        for name in ('metrics_sha256', 'result_sha256', 'result_id'):
            assert summary[name] == opened[name] == facts[name]
        assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
        assert client.call('history.open', key) == opened
        assert client.call('history.report_facts', key) == facts


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
def test_retry_keeps_new_digest_while_history_is_still_locked(tmp_path):
    with _hx_terminal(tmp_path, legacy=True) as (service, job, _):
        store = service.history
        hist = job.directory / 'history.json'
        metrics = Path(job.values['outputs']['metrics'])
        before = metrics.read_bytes()
        with _lock_file(hist, 3):
            with _lock_file(metrics, 0):
                store.on_job_settled(job)
            key = _assert_pending(tmp_path, job.job_id)
            store.retry_pending_seals()
            pending = json.loads(store._db().execute('SELECT summary_json FROM pending_seals').fetchone()[0])
            assert pending['metrics_sha256'] == hashlib.sha256(before).hexdigest()
            metrics.write_bytes(before + b' ')
        _assert_unverified(store, key)
        metrics.write_bytes(before)
        assert store.open_result(**key)['metrics_sha256'] == pending['metrics_sha256']


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
def test_pending_seal_rejects_changed_hx_shape(tmp_path):
    with _hx_terminal(tmp_path) as (service, job, _):
        hist = job.directory / 'history.json'
        with _lock_file(hist, 0):
            service.history.on_job_settled(job)
        key = _assert_pending(tmp_path, job.job_id)
        record = json.loads(hist.read_bytes())
        record['grid_summary']['actual_shape'] = [991, 999]
        publish(hist, record)
        _assert_unverified(service.history, key)
        assert json.loads(hist.read_bytes()) == record


def _assert_bad_index(service, key):
    from tm1.applications.worker.report_facts import report_facts

    store = service.history
    for read in (lambda: store.open_result(**key), lambda: store.open_result(**key, pin_fields=True),
                 lambda: report_facts(service, **key)):
        with pytest.raises(ProtocolError) as error:
            read()
        assert error.value.data['code'] == 'result.invalid'
        assert store.authorized_snapshot(key['job_id']) is None


def test_rebuild_compares_seal_and_index_with_fields(tmp_path):
    with _hx_terminal(tmp_path) as (service, job, _):
        store = service.history
        store.on_job_settled(job)
        path = job.directory / 'history.json'
        original = path.read_bytes()
        seal = json.loads(original)['terminal_summary']
        db = store._db()
        row = db.execute('SELECT * FROM entries').fetchone()
        key = dict(job_id=job.job_id, row_version=row['row_version'])
        for name, value in dict(q_value=seal['q_value'] + 12345, q_unit='W', q_status='missing',
                                converged=not seal['converged'], physical='changed', applicability='changed',
                                design='changed', nu_only_applicability=True).items():
            changed = json.loads(original)
            changed['terminal_summary'][name] = value
            publish(path, changed)
            if name == 'q_value':
                assert store.open_result(**key)['item']['Q']['value'] == row['q_value']
            with pytest.raises(ProtocolError) as err:
                store.rebuild()
            assert err.value.data['code'] == 'history.invalid'
            assert db.execute('SELECT * FROM entries').fetchone() == row
            if name == 'q_value':
                assert store.open_result(**key)['item']['Q']['value'] == row['q_value']
            path.write_bytes(original)
            if name == 'nu_only_applicability':
                continue
            column = name + '_status' if name in ('physical', 'applicability', 'design') else name
            db.execute(f'UPDATE entries SET {column}=?', (value,))
            _assert_bad_index(service, key)
            with pytest.raises(ProtocolError):
                store.rebuild()
            _assert_bad_index(service, key)
            assert db.execute(f'SELECT {column} FROM entries').fetchone()[0] == value
            if name == 'q_value':
                publish(path, changed)
                item, = store.list_entries(visibility='visible')['items']
                assert item['check_status'] == 'verifying' and item['Q']['value'] is None
                path.write_bytes(original)
            db.execute(f'UPDATE entries SET {column}=?', (row[column],))
        changed = json.loads(original)
        changed['grid_summary']['actual_shape'] = [991, 999]
        publish(path, changed)
        db.execute('UPDATE entries SET actual_shape_json=?', (compact([991, 999]),))
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert not list(store.v1_dir.glob('history.sqlite3.backup-*'))


@pytest.mark.parametrize('metric,parent', [('Q', 'bound'), ('dP_A', 'bound'), ('Q', 'legacy'), ('Q', 'running')])
def test_read_and_rebuild_recompute_matching_forged_metrics(tmp_path, metric, parent):
    from tm1.applications.worker.report_facts import report_facts
    from tm1.file_io.result_io import load_result
    from tm1.postprocess.api import evaluate

    with _hx_terminal(tmp_path, legacy=parent == 'legacy') as (service, job, _):
        store = service.history
        if parent == 'running':
            # A crash before Job.settle leaves the child outcome and no parent binding.
            path = job.directory / 'events.jsonl'
            events = [json.loads(line) for line in path.read_bytes().splitlines()]
            assert events[-1]['data']['state'] == 'completed'
            events[-1]['data'] = dict(state='running')
            path.write_bytes(b''.join((compact(event) + '\n').encode() for event in events))
        store.on_job_settled(job)
        key = dict(job_id=job.job_id, row_version=store._db().execute('SELECT row_version FROM entries').fetchone()[0])
        expected = evaluate(load_result(Path(job.values['outputs']['result']))).metrics[metric].value
        assert report_facts(service, **key)['metrics'][metric]['value'] == expected
        row, = store.list_entries(visibility='visible')['items']
        assert row['check_status'] == 'ok' and row['Q']['value'] is not None
        path = job.directory / 'history.json'
        child = job.directory / 'terminal.json'
        metrics = Path(job.values['outputs']['metrics'])
        record = json.loads(path.read_bytes())
        outcome = json.loads(child.read_bytes())
        changed = json.loads(metrics.read_bytes())
        changed['metrics'][metric]['value'] += 12345
        publish(metrics, changed)
        stamp = hashlib.sha256(metrics.read_bytes()).hexdigest()
        if 'metrics_sha256' in outcome['summary']:
            outcome['summary']['metrics_sha256'] = stamp
            publish(child, outcome)
        record['terminal_summary']['metrics_sha256'] = stamp
        if metric == 'Q':
            record['terminal_summary']['q_value'] += 12345
            store._db().execute('UPDATE entries SET q_value=q_value+12345')
        publish(path, record)
        store._db().execute('UPDATE attempts SET metrics_sha256=?', (stamp,))
        for rebuild in (False, True):
            if rebuild:
                with pytest.raises(ProtocolError) as err:
                    store.rebuild()
                assert err.value.data['code'] == 'history.invalid'
            row, = store.list_entries(visibility='visible')['items']
            assert row['check_status'] == 'verifying' and row['converged'] is None
            assert set(row['Q'].values()) == set(row['eligibility'].values()) == {None}
            _assert_bad_index(service, key)
        assert not list(store.v1_dir.glob('history.sqlite3.backup-*'))


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='The digest cache requires Windows file pins')
def test_unbound_list_reuses_verified_pair_but_still_checks_result(tmp_path, monkeypatch):
    from collections import OrderedDict
    from unittest.mock import Mock
    from tm1.applications.worker import history_store
    from tm1.postprocess import api

    with _hx_terminal(tmp_path, legacy=True) as (service, job, _):
        store = service.history
        store.on_job_settled(job)
        result = Path(job.values['outputs']['result'])
        monkeypatch.setattr(history_store, '_verified_pairs', OrderedDict())
        monkeypatch.setattr(api, 'evaluate', Mock(wraps=api.evaluate))
        for _ in range(2):
            row, = store.list_entries(visibility='visible')['items']
            assert row['check_status'] == 'ok' and row['Q']['value'] is not None
        api.evaluate.assert_called_once()
        with _lock_file(result, 0):
            row, = store.list_entries(visibility='visible')['items']
            assert row['check_status'] == 'verifying' and row['Q']['value'] is None
        result.write_bytes(result.read_bytes() + b' ')
        row, = store.list_entries(visibility='visible')['items']
        assert row['check_status'] == 'verifying' and row['Q']['value'] is None


@pytest.mark.parametrize('field,value', [('updated_utc', '2000-01-01T00:00:00Z'), ('warnings', [{'message': 'external'}])])
def test_rebuild_checks_time_and_warnings(tmp_path, field, value):
    with _hx_terminal(tmp_path) as (service, job, _):
        store = service.history
        store.on_job_settled(job)
        path = job.directory / 'history.json'
        record = json.loads(path.read_bytes())
        record['terminal_summary'][field] = value
        publish(path, record)
        row = store._db().execute('SELECT * FROM attempts').fetchone()
        version = store._db().execute('SELECT row_version FROM entries').fetchone()[0]
        with pytest.raises(ProtocolError):
            store.open_result(job_id=job.job_id, row_version=version)
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert row == store._db().execute('SELECT * FROM attempts').fetchone()
        assert not list(store.v1_dir.glob('history.sqlite3.backup-*'))


@pytest.mark.parametrize('failed,sealed', [(True, True), (True, False), (False, True)])
def test_rebuild_without_index_checks_failed_state(tmp_path, monkeypatch, failed, sealed):
    from tm1.applications import recovery

    if failed:
        def fail(*args, **kwargs):
            raise ValueError('injected preparation failure')
        monkeypatch.setattr(recovery, 'prepare_case', fail)
    with _hx_terminal(tmp_path, expected='failed' if failed else 'completed') as (service, job, _):
        store = service.history
        build = store.build_fingerprint
        if sealed:
            store.on_job_settled(job)
        else:
            events = job.directory / 'events.jsonl'
            events.write_bytes(b''.join(events.read_bytes().splitlines(keepends=True)[:-1]))
        path = job.directory / 'history.json'
        record = json.loads(path.read_bytes())
        if not failed:
            record['terminal_summary']['state'] = 'failed'
            publish(path, record)
    store.db_path.rename(store.db_path.with_suffix('.prior'))
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        if failed:
            assert store.rebuild()['entries'] == 1
            row, = store.list_entries(visibility='visible')['items']
            assert row['state'] == 'failed'
            assert json.loads(path.read_bytes())['terminal_summary']['state'] == 'failed'
        else:
            with pytest.raises(ProtocolError):
                store.rebuild()
            assert not store.list_entries(visibility='visible')['items']


@pytest.mark.parametrize('first', ['open', 'report_facts'])
def test_old_completed_index_repairs_missing_seal_on_first_access(tmp_path, first):
    with _hx_terminal(tmp_path, legacy=True) as (service, job, _):
        hist = job.directory / 'history.json'
        original = hist.read_bytes()
        store = service.history
        store.on_job_settled(job)
        # Restore the v0.5.0 state after a failed replacement, including the original index.
        hist.write_bytes(original)
        store._db().execute('DROP TABLE pending_seals')
        store._db().execute('ALTER TABLE attempts DROP COLUMN metrics_sha256')
        state, status, version = store._db().execute('SELECT state, check_status, row_version FROM entries').fetchone()
        assert (state, status) == ('completed', 'ok')
        key = dict(job_id=job.job_id, row_version=version)
    with desktop_worker(tmp_path, f'{uuid4()}-2', hx=True, engine_commit='a' * 40) as (client, _):
        client.call('protocol.hello', HELLO)
        row, = client.call('history.list', dict(visibility='visible'))['items']
        assert row['check_status'] == 'verifying'
        assert set(row['Q'].values()) == set(row['eligibility'].values()) == {None}
        assert client.call('history.' + first, key)['result_id']
        opened = client.call('history.open', key)
        facts = client.call('history.report_facts', key)
        assert opened['item']['check_status'] == 'ok'
        assert opened['item']['Q']['value'] == facts['metrics']['Q']['value']
        assert json.loads(hist.read_bytes())['terminal_summary']['metrics_sha256'] == facts['metrics_sha256']
        with closing(sqlite3.connect(store.db_path)) as db:
            assert db.execute('SELECT metrics_sha256 FROM attempts').fetchone()[0] == facts['metrics_sha256']


def _legacy_cancel(monkeypatch, phase):
    """Simulate a legacy child that checks cancellation after it saves the outputs."""
    from tm1.applications import recovery

    run = recovery.full
    save = recovery.save_metrics
    write = recovery.write_text

    def late_cancel(args, context):
        def cancel_during_run(*args, **kwargs):
            context.emit('control', dict(action='cancel_requested'))
            raise recovery.CancelledError()

        def cancel_during_save(perf, path):
            save(perf, path)
            context.emit('control', dict(action='cancel_requested'))

        def cancel_after_checkpoint(path, text):
            write(path, text)
            if path.name == 'run.json':
                record = json.loads(text)
                if record['state'] == 'running' and record['checkpoint_count']:
                    cancel_during_run()

        if phase == 'running':
            monkeypatch.setattr(recovery, 'prepare_case', cancel_during_run)
            return run(args, context)
        if phase == 'checkpoint':
            monkeypatch.setattr(recovery, 'write_text', cancel_after_checkpoint)
            return run(args, context)
        if phase == 'metrics':
            monkeypatch.setattr(recovery, 'save_metrics', cancel_during_save)
        completed = run(args, context)
        assert completed['state'] == 'completed'
        if phase == 'published':
            context.emit('control', dict(action='cancel_requested'))
        return dict(completed, state='cancelled', summary={})

    monkeypatch.setattr(recovery, 'full', late_cancel)


@pytest.mark.parametrize('phase,sealed', [('published', True), ('metrics', True), ('metrics', False), ('running', False)])
def test_rebuild_legacy_cancellation_requires_control_and_child_evidence(tmp_path, monkeypatch, phase, sealed):
    _legacy_cancel(monkeypatch, phase)
    with _hx_terminal(tmp_path, expected='cancelled', legacy=True) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        original = path.read_bytes()
        store.on_job_settled(job)
        if not sealed:
            path.write_bytes(original)
        events = job.directory / 'events.jsonl'
        raw = events.read_bytes()
        log = [json.loads(line) for line in raw.splitlines()]
        control, = (e for e in log if e['data'].get('action') == 'cancel_requested')
        for timestamp in ('1990-01-01T00:00:00Z', '3000-01-01T00:00:00Z', None):
            if timestamp:
                control['time_utc'] = timestamp
                events.write_bytes(b''.join((compact(e) + '\n').encode() for e in log))
            else:
                events.write_bytes(raw.replace(b'cancel_requested', b'pause_requested'))
            with pytest.raises(ProtocolError):
                store.rebuild()
        events.write_bytes(raw)
        terminal = job.directory / 'terminal.json'
        saved = terminal.read_bytes()
        terminal.unlink()
        with pytest.raises(ProtocolError):
            store.rebuild()
        terminal.write_bytes(saved)
        if phase != 'running':
            metrics = Path(job.values['outputs']['metrics'])
            valid = metrics.read_bytes()
            changed = json.loads(valid)
            changed['metrics']['Q']['value'] += 12345
            publish(metrics, changed)
            with pytest.raises(ProtocolError):
                store.rebuild()
            metrics.write_bytes(valid)
        if not sealed:
            assert path.read_bytes() == original
        assert store.rebuild()['entries'] == 1
        assert json.loads(path.read_bytes())['terminal_summary']['state'] == 'cancelled'
        assert store._db().execute('SELECT state FROM attempts').fetchone()[0] == 'cancelled'
        if not sealed:
            path.write_bytes(original)
    store.db_path.unlink()
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', store.build_fingerprint, hx=True)) as store:
        events.write_bytes(raw.replace(b'cancel_requested', b'pause_requested'))
        with pytest.raises(ProtocolError):
            store.rebuild()
        events.write_bytes(raw)
        assert store.rebuild()['entries'] == 1
        assert json.loads(path.read_bytes())['terminal_summary']['state'] == 'cancelled'
        item, = store.list_entries(visibility='visible')['items']
        assert item['state'] == 'cancelled' and item['Q']['value'] is None


@pytest.mark.parametrize('crash', [False, True])
def test_cancel_before_child_start_has_no_run_to_verify(tmp_path, crash):
    env = _worker_hook(tmp_path, '''
if '--job-child' in sys.argv:
    barrier()
''' + ('''
elif 'worker' in sys.argv:
    from tm1.applications.worker.job_store import Job
    Job.settle = lambda *args, **kwargs: os._exit(73)
''' if crash else ''))
    sid = f'{uuid4()}-1'
    with desktop_worker(tmp_path, sid, hx=True, env=env, exit_codes=(73,) if crash else (0,)) as (client, _):
        client.call('protocol.hello', HELLO)
        jid = client.call('history.submit', _hx_request())['job']['job_id']
        release = _wait_barrier(tmp_path)
        try:
            assert client.call('job.cancel', dict(job_id=jid))['state'] == 'submitted'
        finally:
            release.touch()
        if crash:
            assert client.process.wait(timeout=30) == 73
        else:
            assert not client.wait_state(jid, {'cancelled'})['outputs']
            assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
            item, = client.call('history.list', dict(visibility='visible'))['items']
            assert (item['state'], item['check_status']) == ('cancelled', 'ok')
            client.call('sys.shutdown', {})
    folder = tmp_path / 'v1/runs' / sid / 'jobs' / jid
    assert not json.loads((folder / 'terminal.json').read_bytes())['outputs']
    with desktop_worker(tmp_path, f'{uuid4()}-2', hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
        item, = client.call('history.list', dict(visibility='visible'))['items']
        assert (item['state'], item['check_status']) == ('cancelled', 'ok')
        client.call('sys.shutdown', {})


@pytest.mark.parametrize('last', ['lost', 'running'])
def test_cancel_without_parent_outcome_requires_consistent_evidence(tmp_path, monkeypatch, last):
    _legacy_cancel(monkeypatch, 'running' if last == 'lost' else 'metrics')
    with _hx_terminal(tmp_path, expected='cancelled', legacy=True) as (service, job, _):
        build = service.history.build_fingerprint
        db = service.history.db_path
        events = job.directory / 'events.jsonl'
        path = job.directory / 'history.json'
        original = path.read_bytes()
    log = [json.loads(line) for line in events.read_bytes().splitlines()]
    final = log.pop()
    assert final['data']['state'] == 'cancelled'
    if last == 'lost':
        log.append(dict(final, data=dict(state='lost')))
    valid = b''.join((compact(e) + '\n').encode() for e in log)
    events.write_bytes(valid)
    for keep_index in (True, False):
        if not keep_index:
            path.write_bytes(original)
            db.rename(db.with_suffix('.prior'))
        with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
            for conflict in ('failed', 'completed', 'cancelled'):
                data = dict(final['data'], state=conflict, exit_code=int(conflict == 'cancelled'))
                events.write_bytes(valid + (compact(dict(final, data=data, seq=len(log) + 1)) + '\n').encode())
                with pytest.raises(ProtocolError):
                    store.rebuild()
            events.write_bytes(valid.replace(b'cancel_requested', b'pause_requested'))
            with pytest.raises(ProtocolError):
                store.rebuild()
            events.write_bytes(valid)
            assert store.rebuild() == dict(entries=1, attempts=1, skipped=0)
            row, = store.list_entries(visibility='visible')['items']
            assert (row['state'], row['check_status']) == ('cancelled', 'ok')
            assert events.read_bytes() == valid


def _check_pending_cancel_conflicts(store, path):
    db = store._db()
    disk = path.read_bytes()
    pending = db.execute('SELECT * FROM pending_seals').fetchone()
    assert pending is not None
    for field, bad in (('checkpoint_meta_json', '{}'), ('error_code', 'err'), ('error_message', 'bad')):
        db.execute(f'UPDATE attempts SET {field}=?', (bad,))
        store.retry_pending_seals()
        row, = store.list_entries(visibility='visible')['items']
        assert row['check_status'] == 'verifying'
        with pytest.raises(ProtocolError) as exc:
            store.rebuild()
        assert exc.value.data['code'] == 'history.invalid'
        assert db.execute(f'SELECT {field} FROM attempts').fetchone()[0] == bad
        assert db.execute('SELECT * FROM pending_seals').fetchone() == pending
        assert path.read_bytes() == disk
        db.execute(f'UPDATE attempts SET {field}=NULL')


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('phase', ['running', 'metrics'])
def test_cancel_defers_seal_until_run_is_readable(tmp_path, monkeypatch, phase):
    _legacy_cancel(monkeypatch, phase)
    with _hx_terminal(tmp_path, expected='cancelled', legacy=True) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        run = Path(job.values['outputs']['run'])
        with _lock_file(run, 0):
            store.on_job_settled(job)
            row, = store.list_entries(visibility='visible')['items']
            assert (row['state'], row['check_status'], row['check_reason']) == ('cancelled', 'verifying', 'seal_pending')
            assert 'terminal_summary' not in json.loads(path.read_bytes())
        _check_pending_cancel_conflicts(store, path)
        store._db().execute("UPDATE attempts SET state='running'")
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', store.build_fingerprint, hx=True)) as store:
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert store._db().execute('SELECT state FROM attempts').fetchone()[0] == 'running'
        assert 'terminal_summary' not in json.loads(path.read_bytes())
        store._db().execute("UPDATE attempts SET state='cancelled'")
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', store.build_fingerprint, hx=True)) as store:
        summary = json.loads(path.read_bytes())['terminal_summary']
        attempt = store._db().execute('SELECT * FROM attempts').fetchone()
        for key in ('case_id', 'run_id'):
            assert summary[key] == attempt[key] == json.loads(run.read_bytes())[key]
        assert store.rebuild()['entries'] == 1


@pytest.mark.parametrize('source', ['unfinished', 'legacy', 'pending'])
@pytest.mark.parametrize('keep_index', [True, False])
def test_checkpoint_cancel_rejects_changed_run_case_id(tmp_path, monkeypatch, source, keep_index):
    _legacy_cancel(monkeypatch, 'checkpoint')
    with _hx_terminal(tmp_path, expected='cancelled') as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        assert set(job.values['outputs']) == {'case_manifest', 'case', 'checkpoint', 'run'}
        run = Path(job.values['outputs']['run'])
        valid = run.read_bytes()
        if source == 'legacy':
            store.on_job_settled(job)
            record = json.loads(path.read_bytes())
            record['terminal_summary'].update(case_id=None, run_id=None)
            publish(path, record)
            store._db().execute('UPDATE attempts SET case_id=NULL, run_id=NULL')
        elif source == 'pending':
            run.unlink()
            store.on_job_settled(job)
            assert store._db().execute('SELECT COUNT(*) FROM pending_seals').fetchone()[0] == 1
        original = path.read_bytes()
    if not keep_index:
        store.db_path.unlink()
    case_id = json.loads(valid)['case_id'].encode()
    assert valid.count(case_id) == 1
    run.write_bytes(valid.replace(case_id, str(uuid4()).encode()))
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', store.build_fingerprint, hx=True)) as store:
        db = store._db()
        store.retry_pending_seals(job.job_id)
        with pytest.raises(ProtocolError) as exc:
            store.rebuild()
        assert exc.value.data['code'] == 'history.invalid'
        assert path.read_bytes() == original
        assert not list(store.v1_dir.glob('history.sqlite3.backup-*'))
        assert not db.execute('SELECT 1 FROM attempts WHERE case_id IS NOT NULL').fetchone()
        for pending, in db.execute('SELECT summary_json FROM pending_seals'):
            assert json.loads(pending)['case_id'] is None

        run.write_bytes(valid)
        assert store.rebuild() == dict(entries=1, attempts=1, skipped=0)
        summary = json.loads(path.read_bytes())['terminal_summary']
        attempt = store._db().execute('SELECT * FROM attempts').fetchone()
        assert summary['state'] == attempt['state'] == 'cancelled'
        for key in ('case_id', 'run_id'):
            assert summary[key] == attempt[key] == json.loads(valid)[key]
        if source == 'legacy':
            assert summary['updated_utc'] == record['terminal_summary']['updated_utc']


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('role', ['case_manifest', 'case'])
def test_checkpoint_cancel_waits_for_case_header(tmp_path, monkeypatch, role):
    _legacy_cancel(monkeypatch, 'checkpoint')
    with _hx_terminal(tmp_path, expected='cancelled') as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        original = path.read_bytes()
        with _lock_file(Path(job.values['outputs'][role]), 0):
            store.on_job_settled(job)
            with pytest.raises(ProtocolError) as exc:
                store.rebuild()
            assert exc.value.data['code'] == 'history.invalid'
            assert path.read_bytes() == original
        store.retry_pending_seals()
        summary = json.loads(path.read_bytes())['terminal_summary']
        assert summary['case_id'] == json.loads(Path(job.values['outputs']['run']).read_bytes())['case_id']
        assert store.rebuild()['entries'] == 1


@pytest.mark.parametrize('phase', ['running', 'metrics'])
def test_rebuild_fills_only_missing_cancel_ids(tmp_path, monkeypatch, phase):
    _legacy_cancel(monkeypatch, phase)
    with _hx_terminal(tmp_path, expected='cancelled', legacy=True) as (service, job, _):
        store = service.history
        store.on_job_settled(job)
        path = job.directory / 'history.json'
        record = json.loads(path.read_bytes())
        expected = record['terminal_summary'].copy()
        store._db().execute('UPDATE attempts SET case_id=NULL, run_id=NULL')
    for keep_index in (True, False):
        if not keep_index:
            store.db_path.rename(store.db_path.with_suffix('.prior'))
        record['terminal_summary'].update(case_id=None, run_id=None)
        publish(path, record)
        with closing(HistoryStore(tmp_path, f'{uuid4()}-2', store.build_fingerprint, hx=True)) as store:
            for key in ('case_id', 'run_id'):
                publish(path, dict(record, terminal_summary=dict(record['terminal_summary'], **{key: str(uuid4())})))
                with pytest.raises(ProtocolError):
                    store.rebuild()
            publish(path, record)
            assert store.rebuild()['entries'] == 1
            assert json.loads(path.read_bytes())['terminal_summary'] == expected
            attempt = store._db().execute('SELECT * FROM attempts').fetchone()
            assert all(attempt[k] == expected[k] for k in ('case_id', 'run_id'))


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('bad', [True, False])
def test_legacy_locked_list_hides_unverified_index(tmp_path, bad):
    with _hx_terminal(tmp_path, legacy=True) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        original = path.read_bytes()
        store.on_job_settled(job)
        path.write_bytes(original)
        build = store.build_fingerprint
        db = store._db()
        q, version = db.execute('SELECT q_value, row_version FROM entries').fetchone()
        if bad:
            db.execute('UPDATE entries SET q_value=q_value+12345')
            metrics = Path(job.values['outputs']['metrics'])
            saved = json.loads(metrics.read_bytes())
            saved['metrics']['Q']['value'] += 12345
            publish(metrics, saved)
        db.execute('DROP TABLE pending_seals')
        db.execute('ALTER TABLE attempts DROP COLUMN metrics_sha256')
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        with _lock_file(path, 0):
            row, = store.list_entries(visibility='visible')['items']
            assert row['check_status'] == 'verifying' and row['converged'] is None
            assert set(row['Q'].values()) == set(row['eligibility'].values()) == {None}
        key = dict(job_id=job.job_id, row_version=version)
        if bad:
            _assert_unverified(store, key)
        else:
            assert store.open_result(**key)['item']['Q']['value'] == q
            row, = store.list_entries(visibility='visible')['items']
            assert row['check_status'] == 'ok' and row['Q']['value'] == q


def _partial_legacy_index(tmp_path, missing):
    with _hx_terminal(tmp_path, legacy=True) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        original = path.read_bytes()
        store.on_job_settled(job)
        path.write_bytes(original)
        db = store._db()
        build = store.build_fingerprint
        q = db.execute('SELECT q_value FROM entries').fetchone()[0]
        db.execute('DROP TABLE pending_seals')
        db.execute('ALTER TABLE attempts DROP COLUMN metrics_sha256')
        if missing == 'metrics':
            db.execute('UPDATE attempts SET result_id=NULL')
            db.execute('''UPDATE entries SET q_value=NULL, q_unit=NULL, q_status=NULL, physical_status=NULL,
                          applicability_status=NULL, design_status=NULL''')
        elif missing == 'result':
            db.execute('UPDATE attempts SET result_sha256=NULL')
        else:
            db.execute('UPDATE attempts SET case_id=NULL, run_id=NULL')
        return path, build, q


@pytest.mark.parametrize('field,bad', [('error_code', 'worker.interrupted'), ('error_message', 'stale'),
                                      ('checkpoint_meta_json', '{}')])
@pytest.mark.parametrize('first', ['open', 'rebuild', 'retry'])
def test_legacy_seal_keeps_nonempty_conflicts(tmp_path, field, bad, first, monkeypatch):
    from tm1.applications.worker.report_facts import report_facts

    path, build, q = _partial_legacy_index(tmp_path, 'metrics')
    original = path.read_bytes()
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        db = store._db()
        jid, version = db.execute('SELECT current_job_id, row_version FROM entries').fetchone()
        key = dict(job_id=jid, row_version=version)
        if first == 'retry':
            def deny(*args):
                raise PermissionError('archive in use')

            with monkeypatch.context() as patch:
                patch.setattr(store, '_publish_seal', deny)
                with pytest.raises(ProtocolError):
                    store.open_result(**key)
            assert db.execute('SELECT count(*) FROM pending_seals').fetchone()[0] == 1
        db.execute(f'UPDATE attempts SET {field}=?', (bad,))
        if first == 'rebuild':
            with pytest.raises(ProtocolError):
                store.rebuild()
        with pytest.raises(ProtocolError):
            store.open_result(**key)
        with pytest.raises(ProtocolError):
            report_facts(SimpleNamespace(history=store), **key)
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert tuple(db.execute(f'SELECT metrics_sha256, {field} FROM attempts').fetchone()) == (None, bad)
        assert path.read_bytes() == original
        db.execute(f'UPDATE attempts SET {field}=NULL')
        assert store.open_result(**key)['item']['Q']['value'] == q
        assert store.rebuild()['entries'] == 1


@pytest.mark.parametrize('missing', ['metrics', 'result', 'run'])
def test_direct_rebuild_fills_only_missing_legacy_fields(tmp_path, missing):
    path, build, q = _partial_legacy_index(tmp_path, missing)
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        assert store.rebuild() == dict(entries=1, attempts=1, skipped=0)
        row, = store.list_entries(visibility='visible')['items']
        assert row['check_status'] == 'ok' and row['Q']['value'] == q
        assert json.loads(path.read_bytes())['terminal_summary']['q_value'] == q


@pytest.mark.parametrize('first', ['open', 'report_facts', 'rebuild'])
def test_interrupted_legacy_rebuild_preserves_nonempty_index_fields(tmp_path, monkeypatch, first):
    from tm1.applications.worker.report_facts import report_facts

    path, build, q = _partial_legacy_index(tmp_path, 'metrics')
    with closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)) as store:
        replace = os.replace

        def fail_swap(src, dst):
            if dst == store.db_path:
                raise PermissionError('index in use')
            return replace(src, dst)

        with monkeypatch.context() as patch:
            patch.setattr(os, 'replace', fail_swap)
            with pytest.raises(ProtocolError) as error:
                store.rebuild()
        assert error.value.data['code'] == 'history.unavailable'
        assert store._db().execute('SELECT metrics_sha256 FROM attempts').fetchone()[0] is None
        disk = path.read_bytes()
        assert json.loads(disk)['terminal_summary']['q_value'] == q
    with closing(HistoryStore(tmp_path, f'{uuid4()}-3', build, hx=True)) as store:
        service = SimpleNamespace(history=store)
        db = store._db()
        jid, version, value = db.execute('SELECT current_job_id, row_version, q_value FROM entries').fetchone()
        assert value is None
        key = dict(job_id=jid, row_version=version)
        db.execute('UPDATE entries SET q_value=?', (q + 12345,))
        _assert_bad_index(service, key)
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert db.execute('SELECT q_value FROM entries').fetchone()[0] == q + 12345
        db.execute('UPDATE entries SET q_value=NULL')
        if first == 'rebuild':
            assert store.rebuild()['entries'] == 1
        elif first == 'report_facts':
            assert report_facts(service, **key)['metrics']['Q']['value'] == q
        assert store.open_result(**key)['item']['Q']['value'] == q
        assert report_facts(service, **key)['metrics']['Q']['value'] == q
        assert store.rebuild()['entries'] == 1 and path.read_bytes() == disk


@pytest.mark.parametrize('keep_index', [True, False])
def test_rebuild_unsealed_completed_history(tmp_path, keep_index):
    from tm1.applications.worker.report_facts import report_facts

    with _hx_terminal(tmp_path) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        original = path.read_bytes()
        store.on_job_settled(job)
        # Reproduce an old completed/ok index and a missing terminal summary.
        path.write_bytes(original)
        if not keep_index:
            store._db().execute('DELETE FROM attempts')
            store._db().execute('DELETE FROM entries')
        metrics = Path(job.values['outputs']['metrics'])
        before = metrics.read_bytes()
        changed = json.loads(before)
        changed['metrics']['Q']['value'] += 1
        publish(metrics, changed)
        with pytest.raises(ProtocolError):
            store.rebuild()
        assert path.read_bytes() == original
        metrics.write_bytes(before)
        assert store.rebuild() == dict(entries=1, attempts=1, skipped=0)
        row, = store.list_entries(visibility='visible')['items']
        assert row['state'] == 'completed' and row['check_status'] == 'ok'
        key = dict(job_id=job.job_id, row_version=row['row_version'])
        assert store.open_result(**key)['calibration_evidence'] == report_facts(service, **key)['calibration_evidence']


@pytest.mark.parametrize('fault,trigger', [('read', 'open'), ('replace', 'list'), ('evidence', 'report'),
                                            ('after_replace', 'rebuild')])
def test_pending_seal_rechecks_evidence(tmp_path, monkeypatch, fault, trigger):
    from tm1.applications.worker import history_store as hs
    from tm1.applications.worker.report_facts import report_facts

    with _hx_terminal(tmp_path) as (service, job, request):
        store = service.history
        path = job.directory / 'history.json'
        initial = path.read_bytes()
        with monkeypatch.context() as patch:
            target = {'read': '_read_bounded_json', 'evidence': 'solved_evidence'}.get(fault, 'publish')
            original = getattr(hs, target)

            def fail(*args, **kwargs):
                if fault == 'read' and args[1] != path:
                    return original(*args, **kwargs)
                if fault == 'after_replace':
                    original(*args, **kwargs)
                raise PermissionError('injected seal failure')

            patch.setattr(hs, target, fail)
            store.on_job_settled(job)
            key = _assert_pending(tmp_path, job.job_id)
            assert job.archive_required and 'calibration_evidence' not in job.snapshot()
            if fault != 'after_replace':
                store.on_job_settled(job)
                assert _assert_pending(tmp_path, job.job_id) == key
                assert path.read_bytes() == initial
        if fault == 'replace':
            for member in (path, job.directory / 'job.json', job.directory / 'terminal.json',
                           Path(job.values['outputs']['metrics']), Path(job.values['outputs']['result'])):
                saved = member.read_bytes()
                if member == path:
                    publish(member, dict(json.loads(saved), request_digest='0' * 64))
                elif member.name == 'job.json':
                    publish(member, dict(json.loads(saved), cpu_limit=99))
                elif member.name == 'terminal.json':
                    publish(member, dict(json.loads(saved), state='failed'))
                else:
                    member.write_bytes(saved + b' ')
                with pytest.raises(ProtocolError):
                    store.open_result(**key)
                with pytest.raises(ProtocolError):
                    report_facts(service, **key)
                with pytest.raises(ProtocolError):
                    store.rebuild()
                assert _assert_pending(tmp_path, job.job_id) == key
                assert store.authorized_snapshot(job.job_id) is None
                member.write_bytes(saved)
        before = path.read_bytes()
        if trigger == 'open':
            store.open_result(**key)
        elif trigger == 'report':
            report_facts(service, **key)
        elif trigger == 'list':
            store.list_entries(visibility='visible')
        else:
            store.rebuild()
        sealed = path.read_bytes()
        assert (sealed == before) == (fault == 'after_replace')
        assert not store._db().execute('SELECT * FROM pending_seals').fetchall()
        assert 'ready_age_ms' in job.snapshot()['runtime']
        evidence = job.snapshot()['calibration_evidence']
        assert store.open_result(**key)['calibration_evidence'] == report_facts(service, **key)['calibration_evidence'] == evidence
        assert not store.submit(service, **request)['created']
        assert store.rebuild() == dict(entries=1, attempts=1, skipped=0)
        assert path.read_bytes() == sealed
        forged = json.loads(sealed)
        forged['terminal_summary']['calibration_evidence']['config_sha256'] = '0' * 64
        publish(path, forged)
        with pytest.raises(ProtocolError):
            store.open_result(**key)
        with pytest.raises(ProtocolError):
            report_facts(service, **key)
        assert json.loads(path.read_bytes()) == forged


@contextmanager
def desktop_worker(
    workspace: Path,
    session_id: str,
    *,
    env: dict | None = None,
    engine_commit: str | None = None,
    hx: bool = False,
    exit_codes=(0, 2),
):
    store = workspace / 'v1' / 'runs' / session_id / 'jobs'
    ex_root = workspace / 'v1' / 'exchange'
    run_env = {**os.environ, **(env or {}), 'TM1_FIELD_EXCHANGE_ROOT': str(ex_root)}
    args = [
        sys.executable, str(ROOT / 'main.py'), 'worker',
        '--job-store', str(store),
        '--desktop-workspace', str(workspace),
        '--desktop-session', session_id,
    ]
    if hx:
        args.extend(['--desktop-physics', 'hx-v1'])
    if engine_commit is not None:
        args.extend(['--desktop-engine-commit', engine_commit])
    if library := run_env.get('TPMSHX_NATIVE_SOLVER_EXTENSION'):
        args.extend(['--native-library', library])
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=run_env) as proc:
        client = Client(proc, Catalog(desktop_history=True, desktop_hx=hx))
        try:
            yield client, ex_root
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
            assert proc.wait(timeout=15) in exit_codes


def _worker_hook(tmp_path, code):
    """Inject a test barrier at a file publication in the real Worker or child."""
    folder = tmp_path / 'hooks'
    folder.mkdir()
    (folder / 'sitecustomize.py').write_text('''\
import json, os, sys, time
from pathlib import Path
def barrier():
    root = Path(__file__).parent
    (root / 'ready').touch()
    deadline = time.monotonic() + 30
    while not (root / 'release').exists():
        assert time.monotonic() < deadline
        time.sleep(.01)
''' + code, encoding='utf-8')
    return {'PYTHONPATH': os.pathsep.join(map(str, (folder, ROOT, ROOT / 'src')))}


def _wait_barrier(tmp_path):
    deadline = time.monotonic() + 30
    while not (tmp_path / 'hooks/ready').exists():
        assert time.monotonic() < deadline
        time.sleep(.01)
    return tmp_path / 'hooks/release'


def _check_hx_reads(client, jid):
    rows = client.call('history.list', {'visibility': 'visible'})['items']
    row, = (r for r in rows if r['job_id'] == jid)
    assert (row['state'], row['check_status']) == ('completed', 'ok')
    key = dict(job_id=jid, row_version=row['row_version'])
    opened = client.call('history.open', key)
    facts = client.call('history.report_facts', key)
    assert row['Q']['value'] == opened['item']['Q']['value'] == facts['metrics']['Q']['value']
    return opened


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('phase', ['running', 'metrics', 'failed'])
def test_upgrade_rechecks_stopped_job_after_locked_seal(tmp_path, monkeypatch, phase):
    from tm1.applications import recovery

    if phase == 'failed':
        def fail(*args, **kwargs):
            raise ValueError('injected preparation failure')

        monkeypatch.setattr(recovery, 'prepare_case', fail)
        state = 'failed'
    else:
        _legacy_cancel(monkeypatch, phase)
        state = 'cancelled'
    with _hx_terminal(tmp_path, expected=state, legacy=True) as (service, job, _):
        store = service.history
        path = job.directory / 'history.json'
        build = store.build_fingerprint

        def stop_after_publish(attempt, digest, terminal):
            store._publish_seal(path, json.loads(path.read_bytes()), terminal)
            raise SystemExit(71)

        monkeypatch.setattr(store, '_stage_seal', stop_after_publish)
        with pytest.raises(SystemExit):
            store.on_job_settled(job)
        disk = path.read_bytes()
        assert store._db().execute('SELECT state FROM attempts').fetchone()[0] == 'submitted'
    with ExitStack() as stack:
        with _lock_file(path, 0):
            store = stack.enter_context(closing(HistoryStore(tmp_path, f'{uuid4()}-2', build, hx=True)))
            row, = store.list_entries(visibility='visible')['items']
            assert row['state'] == state and row['check_status'] == 'verifying'
            pending = store._db().execute('SELECT summary_json FROM pending_seals').fetchone()[0]
            assert json.loads(pending)['updated_utc'] is None
        if state == 'cancelled':
            _check_pending_cancel_conflicts(store, path)
    events = job.directory / 'events.jsonl'
    raw = events.read_bytes()
    if state == 'cancelled':
        events.write_bytes(raw.replace(b'cancel_requested', b'pause_requested'))
    else:
        saved = json.loads(disk)
        saved['terminal_summary']['error_message'] = 'changed'
        publish(path, saved)
    with closing(HistoryStore(tmp_path, f'{uuid4()}-3', build, hx=True)) as store:
        with pytest.raises(ProtocolError):
            store.rebuild()
    events.write_bytes(raw)
    path.write_bytes(disk)
    for _ in range(2):
        with closing(HistoryStore(tmp_path, f'{uuid4()}-4', build, hx=True)) as store:
            row, = store.list_entries(visibility='visible')['items']
            assert (row['state'], row['check_status']) == (state, 'ok')
            assert row['updated_utc'] == json.loads(disk)['terminal_summary']['updated_utc']
            assert store.rebuild()['entries'] == 1
            assert path.read_bytes() == disk


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('legacy,locked', [(False, True), (True, True), (True, False)])
def test_crash_after_seal_keeps_verified_settlement_time(tmp_path, legacy, locked):
    env = _worker_hook(tmp_path, '''
if 'worker' in sys.argv and '--job-child' not in sys.argv:
    from tm1.applications.worker.history_store import HistoryStore
    publish = HistoryStore._publish_seal
    def crash(self, path, record, summary):
        publish(self, path, record, summary)
        if 'terminal_summary' not in record and summary['state'] == 'completed':
            os._exit(71)
    HistoryStore._publish_seal = crash
''' + ('''
    # Earlier workers wrote history.json while the index still said submitted.
    HistoryStore._stage_seal = lambda *args, **kwargs: None
''' if legacy else ''))
    sid = f'{uuid4()}-1'
    with desktop_worker(tmp_path, sid, hx=True, env=env, exit_codes=(71,)) as (client, _):
        client.call('protocol.hello', HELLO)
        jid = client.call('history.submit', _hx_request())['job']['job_id']
        assert client.process.wait(timeout=30) == 71
    path = tmp_path / 'v1/runs' / sid / 'jobs' / jid / 'history.json'
    disk = path.read_bytes()
    if not locked:
        changed = json.loads(disk)
        changed['terminal_summary']['updated_utc'] = '2000-01-01T00:00:00Z'
        publish(path, changed)
    lock = _lock_file(path, 0) if locked else nullcontext()
    with lock, desktop_worker(tmp_path, f'{uuid4()}-2', hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        row, = client.call('history.list', dict(visibility='visible'))['items']
        assert row['check_status'] == 'verifying' and row['Q']['value'] is None
        with closing(sqlite3.connect(tmp_path / 'v1/history.sqlite3')) as db:
            pending = json.loads(db.execute('SELECT summary_json FROM pending_seals').fetchone()[0])
        if legacy:
            assert pending['updated_utc'] is None
        else:
            assert row['updated_utc'] == pending['updated_utc'] == json.loads(disk)['terminal_summary']['updated_utc']
        client.call('sys.shutdown', {})
    if legacy:
        stamp = json.loads(disk)['terminal_summary']['updated_utc']
        events = [json.loads(line) for line in (path.parent / 'events.jsonl').read_bytes().splitlines()]
        running = next(e['time_utc'] for e in events if e['data'].get('state') == 'running')
        for field, value in [('q_value', -1), ('updated_utc', '2000-01-01T00:00:00Z'),
                             ('updated_utc', running), ('updated_utc', stamp.split('+')[0])]:
            changed = json.loads(disk)
            changed['terminal_summary'][field] = value
            publish(path, changed)
            with desktop_worker(tmp_path, f'{uuid4()}-2', hx=True) as (client, _):
                client.call('protocol.hello', HELLO)
                assert 'error' in client.response(client.send('history.rebuild', {}))
                _assert_pending(tmp_path, jid)
        path.write_bytes(disk)
    for i in (3, 4):
        with desktop_worker(tmp_path, f'{uuid4()}-{i}', hx=True) as (client, _):
            client.call('protocol.hello', HELLO)
            opened = _check_hx_reads(client, jid)
            assert opened['item']['updated_utc'] == json.loads(disk)['terminal_summary']['updated_utc']
            assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
            assert _check_hx_reads(client, jid) == opened and path.read_bytes() == disk


@pytest.mark.parametrize('before', [False, True])
def test_cancel_at_completed_run_publication(tmp_path, before):
    with _hx_terminal(tmp_path) as (service, prior, _):
        service.history.on_job_settled(prior)
    env = _worker_hook(tmp_path, f'''
if '--job-child' in sys.argv:
    from tm1.applications import recovery
    write = recovery.write_text
    def watch(path, text):
        done = path.name == 'run.json' and json.loads(text)['state'] == 'completed'
        if done and {before}:
            barrier()
        write(path, text)
        if done and not {before}:
            barrier()
    recovery.write_text = watch
''')
    sid = f'{uuid4()}-2'
    request = _hx_request()
    expected = 'cancelled' if before else 'completed'
    with desktop_worker(tmp_path, sid, env=env, hx=True, engine_commit='a' * 40) as (client, _):
        client.call('protocol.hello', HELLO)
        jid = client.call('history.submit', request)['job']['job_id']
        release = _wait_barrier(tmp_path)
        try:
            ack = client.call('job.cancel', dict(job_id=jid))
            assert ack['cancel_requested'] and ack['state'] == 'running'
            time.sleep(.2)
        finally:
            release.touch()
        job = client.wait_state(jid, {'cancelled', 'completed', 'failed'})
        directory = tmp_path / 'v1/runs' / sid / 'jobs' / jid
        child = json.loads((directory / 'terminal.json').read_bytes())
        seal = json.loads((directory / 'history.json').read_bytes())['terminal_summary']
        run = json.loads(Path(job['outputs']['run']).read_bytes())
        assert job['state'] == child['state'] == seal['state'] == run['state'] == expected
        assert client.call('history.rebuild', {}) == dict(entries=2, attempts=2, skipped=0)
        _check_hx_reads(client, prior.job_id)
        if not before:
            _check_hx_reads(client, jid)
    db = tmp_path / 'v1/history.sqlite3'
    for keep_index in (True, False):
        if not keep_index:
            db.rename(db.with_suffix('.prior'))
        with desktop_worker(tmp_path, f'{uuid4()}-3', hx=True, engine_commit='a' * 40) as (client, _):
            client.call('protocol.hello', HELLO)
            assert client.call('history.rebuild', {}) == dict(entries=2, attempts=2, skipped=0)
            _check_hx_reads(client, prior.job_id)


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != 'nt', reason='CreateFileW requires Windows')
@pytest.mark.parametrize('share', [0, 3])
def test_online_terminal_lock_keeps_worker_responsive(tmp_path, share):
    env = _worker_hook(tmp_path, '''
if '--job-child' in sys.argv:
    from tm1.applications.worker import job_child
    publish = job_child.publish
    def watch(path, value):
        publish(path, value)
        if path.name == 'terminal.json' and value['state'] == 'completed':
            barrier()
    job_child.publish = watch
''')
    sid = f'{uuid4()}-1'
    with desktop_worker(tmp_path, sid, env=env, hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        jid = client.call('history.submit', _hx_request())['job']['job_id']
        release = _wait_barrier(tmp_path)
        terminal = tmp_path / 'v1/runs' / sid / 'jobs' / jid / 'terminal.json'
        with _lock_file(terminal, share):
            release.touch()
            time.sleep(.85)
            job = client.wait_state(jid, {'lost', 'completed', 'failed'}, timeout=10)
            row, = client.call('history.list', dict(visibility='visible'))['items']
            if not share:
                assert job['state'] == row['state'] == 'lost'
                assert row['check_status'] == 'verifying' and row['Q']['value'] is None
                assert row['check_reason'] == 'terminal_unreadable'
            else:
                assert job['state'] == 'completed'
        job = client.wait_state(jid, {'completed', 'failed'}, timeout=10)
        assert job['state'] == 'completed' and job['exit_code'] == 0
        _check_hx_reads(client, jid)
        assert client.call('history.rebuild', {}) == dict(entries=1, attempts=1, skipped=0)
        client.call('sys.shutdown', {})


def test_stdio_rejects_mismatched_desktop_workspace_args(tmp_path: Path):
    ws = tmp_path / 'ws'
    ws.mkdir()
    bad_store = tmp_path / 'elsewhere' / 'jobs'
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / 'main.py'), 'worker',
            '--job-store', str(bad_store),
            '--desktop-workspace', str(ws),
            '--desktop-session', f'{uuid4()}-100',
        ],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode != 0
    assert not bad_store.exists()


def test_single_writer_worker_lock_blocks_second_store(tmp_path: Path):
    ws = tmp_path / 'ws'
    s1 = HistoryStore(ws, f'{uuid4()}-1', _fake_fp())
    try:
        with pytest.raises(ProtocolError) as err:
            HistoryStore(ws, f'{uuid4()}-2', _fake_fp())
        assert err.value.data['code'] == 'history.busy'
    finally:
        s1.close()
    # Lock released cleanly on close; next Worker opens immediately.
    s2 = HistoryStore(ws, f'{uuid4()}-3', _fake_fp())
    s2.close()


def test_history_list_cursor_requires_ascii_sqlite_integer(tmp_path):
    with desktop_worker(tmp_path, f'{uuid4()}-1', hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        for value in ('²', '١', '-1', '+1', '1:2', '', '9223372036854775808', '0' * 20, '9' * 5000):
            params = dict(visibility='visible', cursor='visible:' + value)
            error = client.response(client.send('history.list', params))['error']
            assert (error['code'], error['data']['code']) == (-32602, 'protocol.invalid_arguments')
            assert error['data']['details']['path'] == 'params.cursor'
        for value in ('0', '9223372036854775807'):
            page = client.call('history.list', dict(visibility='visible', cursor='visible:' + value))
            assert page['items'] == [] and page['next_cursor'] is None
        client.call('sys.shutdown', {})


def test_batch_finds_exact_visible_and_hidden_entries(tmp_path):
    with desktop_worker(tmp_path, f'{uuid4()}-1') as (client, _):
        client.call('protocol.hello', HELLO)
        ids = []
        for label in ('one', 'two'):
            job = client.call('history.submit', dict(
                kind='full', config=_fast_2d_config(), request_id=str(uuid4()),
                source=dict(kind='file', label=label + '.json')))['job']
            ids.append(job['job_id'])
            assert client.wait_state(ids[-1], {'completed', 'failed'})['state'] == 'completed'
        entries = client.call('history.list', dict(visibility='visible'))['items']
        client.call('history.set_hidden', dict(job_id=ids[0], hidden=True, row_version=entries[-1]['row_version']))
        expected = {}
        for visibility in ('visible', 'hidden'):
            item, = client.call('history.list', dict(visibility=visibility))['items']
            expected[item['job_id']] = item
        assert client.call('history.batch', dict(job_ids=[*ids, ids[0], str(uuid4())])) == expected
        assert client.call('history.batch', dict(job_ids=[ids[0]]*64)) == {ids[0]: expected[ids[0]]}
        assert client.call('history.batch', dict(job_ids=[])) == {}
        assert client.call('history.batch', dict(job_ids=[str(uuid4())])) == {}
        for bad in (ids[0], [ids[0]]*65, ['invalid'], [None]):
            error = client.response(client.send('history.batch', dict(job_ids=bad)))['error']
            assert error['data']['code'] == 'protocol.invalid_arguments'
        client.call('sys.shutdown', {})


def test_corrupt_and_future_schema_db_not_overwritten(tmp_path: Path):
    ws = tmp_path / 'ws'
    v1 = ws / 'v1'
    v1.mkdir(parents=True)
    db = v1 / 'history.sqlite3'

    # 1. Corrupt bytes preserved intact; raises history.corrupt.
    corrupt_bytes = b'not-a-valid-sqlite-header-at-all'
    db.write_bytes(corrupt_bytes)
    with pytest.raises(ProtocolError) as e1:
        HistoryStore(ws, f'{uuid4()}-1', _fake_fp())
    assert e1.value.data['code'] == 'history.corrupt'
    assert db.read_bytes() == corrupt_bytes

    # 2. Future schema version refused without downgrading.
    db.unlink()
    c = sqlite3.connect(str(db))
    c.execute('PRAGMA user_version = 99')
    c.commit()
    c.close()
    with pytest.raises(ProtocolError) as e2:
        HistoryStore(ws, f'{uuid4()}-2', _fake_fp())
    assert e2.value.data['code'] == 'history.schema_unsupported'


def test_crash_reconciliation_pending_lost_busy_and_rebuild(tmp_path: Path):
    ws = tmp_path / 'ws'
    sid = f'{uuid4()}-42'
    fp = _fake_fp()
    store = HistoryStore(ws, sid, fp)
    conn = store._db()
    now = utc_now()
    fp_json = compact(fp)

    # Seed 3 unfinished attempts simulating distinct crash windows:
    # #1 pending without job.json -> failed (worker.not_started)
    # #2 submitted with busy child.lock -> stays lost / verifying
    # #3 submitted without child.lock or terminal.json -> interrupted
    ids = [str(uuid4()) for _ in range(3)]
    reqs = [str(uuid4()) for _ in range(3)]
    conn.execute('BEGIN IMMEDIATE')
    for idx, (jid, rid, st) in enumerate(zip(ids, reqs, ('pending', 'submitted', 'submitted'), strict=True), start=1):
        conn.execute(
            '''INSERT INTO entries (
                number, root_job_id, current_job_id, last_paused_job_id, latest_attempt_no,
                created_utc, updated_utc, label, source_kind, source_ref,
                dimension, topology, fluid_a, fluid_b, actual_shape_json,
                state, hidden, row_version, build_fingerprint_json
            ) VALUES (?, ?, ?, NULL, 1, ?, ?, ?, 'template', 'air-2d', 2, 'Gyroid', 'air', 'air', '[10,6]', ?, 0, 1, ?)''',
            (idx, jid, jid, now, now, f'Case {idx}', st, fp_json),
        )
        conn.execute(
            '''INSERT INTO attempts (
                job_id, root_job_id, parent_job_id, number, attempt_no,
                request_id, idempotency_key, request_digest, session_id,
                route, cpu_limit, checkpoint_interval_s, state, created_utc, updated_utc,
                build_fingerprint_json
            ) VALUES (?, ?, NULL, ?, 1, ?, ?, ?, ?, 'run.full', 1, 60, ?, ?, ?, ?)''',
            (jid, jid, idx, rid, f'run-{rid}', f'd-{idx}', sid, st, now, now, fp_json),
        )
    conn.execute('COMMIT')

    # Job #2 has job.json and an active child.lock held by another owner.
    j2_dir = store.job_dir(sid, ids[1])
    j2_dir.mkdir(parents=True, exist_ok=True)
    publish(j2_dir / 'job.json', {'job_id': ids[1]})
    j3_dir = store.job_dir(sid, ids[2])
    j3_dir.mkdir(parents=True, exist_ok=True)
    publish(j3_dir / 'job.json', {'job_id': ids[2]})
    store.close()

    with hold_lock(j2_dir / 'child.lock'):
        s2 = HistoryStore(ws, f'{uuid4()}-43', fp)
        try:
            items = {item['number']: item for item in s2.list_entries(visibility='visible')['items']}
            assert items[1]['state'] == 'failed'
            assert items[2]['state'] == 'lost' and items[2]['check_status'] == 'verifying'
            assert items[3]['state'] == 'interrupted'
        finally:
            s2.close()


def test_scale_pagination_1000_entries_zero_hdf5_and_fast(tmp_path: Path):
    ws = tmp_path / 'ws'
    sid = f'{uuid4()}-99'
    fp = _fake_fp()
    store = HistoryStore(ws, sid, fp)
    try:
        conn = store._db()
        now = utc_now()
        fp_json = compact(fp)
        conn.execute('BEGIN IMMEDIATE')
        for n in range(1, 1001):
            jid = str(uuid4())
            rid = str(uuid4())
            hidden = 1 if n % 10 == 0 else 0
            conn.execute(
                '''INSERT INTO entries (
                    number, root_job_id, current_job_id, last_paused_job_id, latest_attempt_no,
                    created_utc, updated_utc, label, source_kind, source_ref,
                    dimension, topology, fluid_a, fluid_b, actual_shape_json,
                    q_value, q_unit, q_status, converged, state, hidden, row_version, build_fingerprint_json
                ) VALUES (?, ?, ?, NULL, 1, ?, ?, ?, 'template', 'air-2d', 2, 'Gyroid', 'air', 'air', '[10,6]',
                          100.0, 'W/m', 'available', 1, 'completed', ?, 1, ?)''',
                (n, jid, jid, now, now, f'Run {n}', hidden, fp_json),
            )
            conn.execute(
                '''INSERT INTO attempts (
                    job_id, root_job_id, parent_job_id, number, attempt_no,
                    request_id, idempotency_key, request_digest, session_id,
                    route, cpu_limit, checkpoint_interval_s, state, created_utc, updated_utc,
                    build_fingerprint_json
                ) VALUES (?, ?, NULL, ?, 1, ?, ?, ?, ?, 'run.full', 1, 60, 'completed', ?, ?, ?)''',
                (jid, jid, n, rid, f'run-{rid}', f'dg-{n}', sid, now, now, fp_json),
            )
        conn.execute('COMMIT')

        # Paginate all 900 visible entries in pages of 30; verify strict descending order, no dupes, P95 < 100 ms.
        seen: list[int] = []
        cursor = None
        latencies_ms: list[float] = []
        while True:
            t0 = time.perf_counter()
            page = store.list_entries(visibility='visible', limit=30, cursor=cursor)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert page['total'] == 900
            seen.extend(item['number'] for item in page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        assert len(seen) == 900 and len(set(seen)) == 900
        assert seen == sorted(seen, reverse=True)
        latencies_ms.sort()
        assert latencies_ms[len(latencies_ms) // 2] < 100.0
        p95_budget_ms = 250.0 if os.environ.get('CI') else 100.0
        assert latencies_ms[int(0.95 * (len(latencies_ms) - 1))] < p95_budget_ms

        hidden_page = store.list_entries(visibility='hidden', limit=100)
        assert hidden_page['total'] == 100 and len(hidden_page['items']) == 100
    finally:
        store.close()


def test_build_fingerprint_mismatch_detection():
    base = _fake_fp('a' * 40, 'solver-b1')
    assert compare_build_fingerprints(base, base) == []
    diff_commit = _fake_fp('b' * 40, 'solver-b1')
    assert 'engine_commit' in compare_build_fingerprints(base, diff_commit)
    diff_solver = _fake_fp('a' * 40, 'solver-b2')
    assert 'solver_build_id' in compare_build_fingerprints(base, diff_solver)
    no_commit = _fake_fp('', 'solver-b1')
    assert 'engine_commit.unverified' in compare_build_fingerprints(no_commit, base)


def test_desktop_worker_cross_restart_dedup_open_hide_rebuild_and_tamper(tmp_path: Path):
    ws = tmp_path / '桌面 工作区'
    ws.mkdir()
    cfg = _fast_2d_config()
    req1 = str(uuid4())
    req2 = str(uuid4())
    source = {'kind': 'template', 'id': 'air-2d', 'label': '空气 2D'}

    # Session 1: submit req1, verify dedup + conflict, complete, submit req2 with identical config -> distinct number/dir.
    with desktop_worker(ws, f'{uuid4()}-1001') as (client, ex_root):
        hello = client.call('protocol.hello', HELLO)
        assert 'history.submit' in hello['operations']
        assert 'build_fingerprint' in hello

        sub1 = client.call('history.submit', {
            'request_id': req1, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source,
        })
        assert sub1['created'] is True and sub1['number'] == 1
        jid1 = sub1['job']['job_id']

        # Same request_id + same spec -> idempotent reply, created=False.
        dup = client.call('history.submit', {
            'request_id': req1, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source,
        })
        assert dup['created'] is False and dup['job']['job_id'] == jid1 and dup['number'] == 1

        # Same request_id + different spec -> job.idempotency_conflict.
        mut_cfg = json.loads(json.dumps(cfg))
        mut_cfg['fluid_A']['T_in_K'] = 550.0
        conflict = client.response(client.send('history.submit', {
            'request_id': req1, 'kind': 'full', 'config': mut_cfg, 'resolved': mut_cfg, 'source': source,
        }))['error']
        assert conflict['data']['code'] == 'job.idempotency_conflict'

        done1 = client.wait_state(jid1, {'completed'})
        assert done1['state'] == 'completed'

        # Lookup by request_id.
        look = client.call('history.lookup', {'request_id': req1})
        assert look['found'] is True and look['job_id'] == jid1 and look['state'] == 'completed' and look['number'] == 1

        # Second distinct request_id with identical config creates entry #2.
        sub2 = client.call('history.submit', {
            'request_id': req2, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source,
        })
        assert sub2['created'] is True and sub2['number'] == 2 and sub2['job']['job_id'] != jid1
        jid2 = sub2['job']['job_id']
        assert client.wait_state(jid2, {'completed'})['state'] == 'completed'

        assert client.call('sys.shutdown', {}) == {}

    # Session 2 (fresh Worker, fresh session_id): cross-restart list, dedup, unauthorized refusal, open + /0 + /1, hide, rebuild.
    with desktop_worker(ws, f'{uuid4()}-2002') as (client, ex_root):
        hello2 = client.call('protocol.hello', HELLO)
        token = hello2['field_exchange_session']

        # Cross-session retry of req1 returns existing entry without respawning!
        cross_dup = client.call('history.submit', {
            'request_id': req1, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source,
        })
        assert cross_dup['created'] is False and cross_dup['job']['job_id'] == jid1

        listing = client.call('history.list', {'visibility': 'visible', 'limit': 10})
        assert listing['total'] == 2
        assert [it['number'] for it in listing['items']] == [2, 1]
        item1 = listing['items'][1]
        assert item1['job_id'] == jid1 and item1['state'] == 'completed' and item1['Q']['unit'] == 'W/m'

        # Exporting historical job_id BEFORE history.open MUST fail (job.not_found).
        unauth = client.response(client.send('result.export_field_block', {'job_id': jid1}))['error']
        assert unauth['data']['code'] == 'job.not_found'

        # Authorize via history.open, then export /0 and /1 pressure cleanly.
        opened = client.call('history.open', {'job_id': jid1, 'row_version': item1['row_version']})
        assert opened['job_id'] == jid1 and opened['config']['fluid_A']['T_in_K'] == 600.0
        rid1 = opened['result_id']

        blk = client.call('result.export_field_block', {'job_id': jid1, 'expected_result_id': rid1})
        assert (ex_root / token / f"{blk['resource_id']}.bin").is_file()
        assert client.call('result.release_block', {'resource_id': blk['resource_id']}) == {'released': True}

        grp = client.call('result.export_field_group', {'job_id': jid1, 'expected_result_id': rid1, 'group': 'pressure'})
        assert grp['group'] == 'pressure'
        assert client.call('result.release_block', {'resource_id': grp['resource_id']}) == {'released': True}

        # Hide entry #1 reversibly, verify counts and idempotency, then rebuild and confirm hidden flag survives!
        h1 = client.call('history.set_hidden', {'job_id': jid1, 'hidden': True, 'row_version': item1['row_version']})
        assert h1['item']['hidden'] is True
        # Idempotent retry with same old row_version succeeds.
        h1_dup = client.call('history.set_hidden', {'job_id': jid1, 'hidden': True, 'row_version': item1['row_version']})
        assert h1_dup['item']['hidden'] is True
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 1
        assert client.call('history.list', {'visibility': 'hidden'})['total'] == 1

        rebuilt = client.call('history.rebuild', {})
        assert rebuilt == {'entries': 2, 'attempts': 2, 'skipped': 0}
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 1
        hidden_after = client.call('history.list', {'visibility': 'hidden'})
        assert hidden_after['total'] == 1 and hidden_after['items'][0]['job_id'] == jid1

        # Missing results.h5 blocks history.open cleanly while history.parameters still succeeds!
        res_file = ws / 'v1' / 'runs' / opened['session_id'] / f'run-{req1}' / 'results.h5'
        saved_bytes = res_file.read_bytes()
        res_file.unlink()
        h_ver = hidden_after['items'][0]['row_version']
        miss = client.response(client.send('history.open', {'job_id': jid1, 'row_version': h_ver}))['error']
        assert miss['data']['code'] == 'history.missing'
        params = client.call('history.parameters', {'job_id': jid1, 'row_version': h_ver})
        assert params['config']['fluid_A']['T_in_K'] == 600.0 and params['number'] == 1

        # Restoring tampered bytes fails digest check; restoring exact bytes succeeds again!
        res_file.write_bytes(saved_bytes[:-1] + bytes([saved_bytes[-1] ^ 0xFF]))
        bad = client.response(client.send('history.open', {'job_id': jid1, 'row_version': h_ver}))['error']
        assert bad['data']['code'] == 'result.invalid'
        res_file.write_bytes(saved_bytes)
        ok_again = client.call('history.open', {'job_id': jid1, 'row_version': h_ver})
        assert ok_again['result_id'] == rid1

        # Unhide entry #1 cleanly.
        unh = client.call('history.set_hidden', {'job_id': jid1, 'hidden': False, 'row_version': h_ver})
        assert unh['item']['hidden'] is False
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 2

        assert client.call('sys.shutdown', {}) == {}


def test_c11_m1_m2_m3_m4_regressions(tmp_path: Path):
    """Adversarial regressions for C1.1-M1 (job.submit), M2 (corrupt visibility), M3 (auth revoke), M4 (lock order)."""
    ws = tmp_path / 'm1234 ws'
    ws.mkdir()
    cfg = _fast_2d_config()
    req1 = str(uuid4())
    source = {'kind': 'template', 'id': 'air-2d', 'label': '空气 2D'}
    sid1 = f'{uuid4()}-5001'

    with desktop_worker(ws, sid1) as (client, ex_root):
        hello = client.call('protocol.hello', HELLO)
        assert 'job.submit' not in hello['operations']

        # M1: job.submit (full, resume, args_file) rejected cleanly on wire with zero files created.
        for params in (
            {'route': 'run.full', 'idempotency_key': 'run-17', 'cpu_limit': 1, 'args': {'config': cfg, 'output_dir': str(tmp_path / 'out')}},
            {'route': 'run.resume', 'idempotency_key': 'run-18', 'cpu_limit': 1, 'args': {'checkpoint_file': 'x', 'output_dir': str(tmp_path / 'out2')}},
            {'route': 'run.full', 'idempotency_key': 'run-19', 'cpu_limit': 1, 'args_file': 'inputs/run-19.json'},
        ):
            err = client.response(client.send('job.submit', params))['error']
            assert (err['code'], err['data']['code']) == (-32601, 'protocol.invalid_arguments')
        assert not (tmp_path / 'out').exists()
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 0

        # Create one completed entry via history.submit.
        sub = client.call('history.submit', {
            'request_id': req1, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source,
        })
        jid1 = sub['job']['job_id']
        assert client.wait_state(jid1, {'completed'})['state'] == 'completed'

        # M4: Second Worker subprocess (same session AND different session) must fail BEFORE touching worker.log or jobs!
        log1 = ws / 'v1' / 'runs' / sid1 / 'jobs' / 'worker.log'
        log1_bytes_before = log1.read_bytes()
        for sid_other in (sid1, f'{uuid4()}-5002'):
            other_store = ws / 'v1' / 'runs' / sid_other / 'jobs'
            p2 = subprocess.run(
                [
                    sys.executable, str(ROOT / 'main.py'), 'worker',
                    '--job-store', str(other_store),
                    '--desktop-workspace', str(ws),
                    '--desktop-session', sid_other,
                ],
                capture_output=True, text=True, check=False,
            )
            assert p2.returncode == 3
            if sid_other != sid1:
                assert not other_store.exists()
        assert log1.read_bytes() == log1_bytes_before
        assert client.call('sys.shutdown', {}) == {}

    # M4: Reusing non-empty old session jobs dir after Worker 1 exits is ALSO rejected without modifying worker.log!
    log1_after_exit = log1.read_bytes()
    p_reuse = subprocess.run(
        [
            sys.executable, str(ROOT / 'main.py'), 'worker',
            '--job-store', str(ws / 'v1' / 'runs' / sid1 / 'jobs'),
            '--desktop-workspace', str(ws),
            '--desktop-session', sid1,
        ],
        capture_output=True, text=True, check=False,
    )
    assert p_reuse.returncode == 3
    assert log1.read_bytes() == log1_after_exit

    # M4: Symlink worker.log in fresh session is rejected before opening.
    sid_sym = f'{uuid4()}-5003'
    sym_jobs = ws / 'v1' / 'runs' / sid_sym / 'jobs'
    sym_jobs.mkdir(parents=True)
    sentinel = tmp_path / 'sentinel.log'
    sentinel.write_text('keep', encoding='utf-8')
    os.symlink(sentinel, sym_jobs / 'worker.log')
    p_sym = subprocess.run(
        [
            sys.executable, str(ROOT / 'main.py'), 'worker',
            '--job-store', str(sym_jobs),
            '--desktop-workspace', str(ws),
            '--desktop-session', sid_sym,
        ],
        capture_output=True, text=True, check=False,
    )
    assert p_sym.returncode == 3
    assert sentinel.read_text(encoding='utf-8') == 'keep'

    # Session 2: verify M2 (corrupt visibility never unhides on rebuild) & M3 (failed open revokes all 3 export ops).
    with desktop_worker(ws, f'{uuid4()}-5004') as (client, _ex_root):
        client.call('protocol.hello', HELLO)
        item = client.call('history.list', {'visibility': 'visible'})['items'][0]
        ver = item['row_version']
        opened = client.call('history.open', {'job_id': jid1, 'row_version': ver})
        rid1 = opened['result_id']

        # M3a: Rebuild clears prior authorization -> all 3 export ops must reject.
        client.call('history.rebuild', {})
        for method, params in (
            ('result.export_field_block', {'job_id': jid1, 'expected_result_id': rid1}),
            ('result.export_field_group', {'job_id': jid1, 'expected_result_id': rid1, 'group': 'pressure'}),
            ('result.export_surface_mesh', {'job_id': jid1, 'expected_result_id': rid1, 'phase': 'S', 'field': 'Ts'}),
        ):
            e = client.response(client.send(method, params))['error']
            assert e['data']['code'] == 'job.not_found'

        # Authorize again, then tamper results.h5 -> reopen fails with result.invalid AND revokes authorization!
        client.call('history.open', {'job_id': jid1, 'row_version': ver})
        res_file = ws / 'v1' / 'runs' / sid1 / f'run-{req1}' / 'results.h5'
        orig_res = res_file.read_bytes()
        res_file.write_bytes(orig_res[:-1] + bytes([orig_res[-1] ^ 0x55]))
        e_open = client.response(client.send('history.open', {'job_id': jid1, 'row_version': ver}))['error']
        assert e_open['data']['code'] == 'result.invalid'
        for method, params in (
            ('result.export_field_block', {'job_id': jid1, 'expected_result_id': rid1}),
            ('result.export_field_group', {'job_id': jid1, 'expected_result_id': rid1, 'group': 'pressure'}),
            ('result.export_surface_mesh', {'job_id': jid1, 'expected_result_id': rid1, 'phase': 'S', 'field': 'Ts'}),
        ):
            e = client.response(client.send(method, params))['error']
            assert e['data']['code'] == 'job.not_found'
        res_file.write_bytes(orig_res)

        # M3b: Missing required field in history.json -> history.invalid (never KeyError) and zero authorization.
        hfile = ws / 'v1' / 'runs' / sid1 / 'jobs' / jid1 / 'history.json'
        orig_h = hfile.read_bytes()
        hdoc = json.loads(orig_h.decode('utf-8'))
        del hdoc['inlets_k']
        hfile.write_text(json.dumps(hdoc), encoding='utf-8')
        e_h = client.response(client.send('history.open', {'job_id': jid1, 'row_version': ver}))['error']
        assert e_h['data']['code'] == 'history.invalid'
        e_exp = client.response(client.send('result.export_field_block', {'job_id': jid1}))['error']
        assert e_exp['data']['code'] == 'job.not_found'
        hfile.write_bytes(orig_h)

        # M2: Hide entry, then test corrupt / invalid / wrong-id / symlink visibility.json -> rebuild MUST refuse and keep hidden!
        h_resp = client.call('history.set_hidden', {'job_id': jid1, 'hidden': True, 'row_version': ver})
        assert h_resp['item']['hidden'] is True
        vfile = ws / 'v1' / 'runs' / sid1 / 'jobs' / jid1 / 'visibility.json'
        orig_v = vfile.read_bytes()

        for bad_payload in (
            b'{truncated',
            json.dumps({'format': 'tm1.history-visibility/1', 'root_job_id': str(uuid4()), 'hidden': False, 'row_version': 9}).encode(),
            json.dumps({'format': 'tm1.history-visibility/1', 'root_job_id': jid1, 'hidden': 'false', 'row_version': 9}).encode(),
            json.dumps({'format': 'tm1.history-visibility/1', 'root_job_id': jid1, 'hidden': False, 'row_version': 0}).encode(),
        ):
            vfile.write_bytes(bad_payload)
            e_reb = client.response(client.send('history.rebuild', {}))['error']
            assert e_reb['data']['code'] == 'history.visibility_corrupt'
            assert client.call('history.list', {'visibility': 'visible'})['total'] == 0
            assert client.call('history.list', {'visibility': 'hidden'})['total'] == 1

        # Missing visibility.json while DB still knows entry is hidden -> rebuild preserves hidden=True!
        vfile.unlink()
        client.call('history.rebuild', {})
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 0
        assert client.call('history.list', {'visibility': 'hidden'})['total'] == 1

        # Symlink visibility.json -> rebuild refuses cleanly.
        os.symlink(sentinel, vfile)
        e_sym = client.response(client.send('history.rebuild', {}))['error']
        assert e_sym['data']['code'] == 'history.visibility_corrupt'
        vfile.unlink()
        vfile.write_bytes(orig_v)

        assert client.call('sys.shutdown', {}) == {}


def test_c11_m2_r2_visibility_version_conflict_and_precedence(tmp_path: Path):
    """Verify same-version visibility conflicts reject without exposing hidden rows, while valid versions follow strict precedence."""
    ws = tmp_path / 'm2 r2 ws'
    ws.mkdir()
    cfg = _fast_2d_config()
    req = str(uuid4())
    sid1 = f'{uuid4()}-6101'
    source = {'kind': 'template', 'id': 'air-2d', 'label': '空气 2D'}

    with desktop_worker(ws, sid1) as (client, _ex):
        client.call('protocol.hello', HELLO)
        sub = client.call('history.submit', {'request_id': req, 'kind': 'full', 'config': cfg, 'resolved': cfg, 'source': source})
        jid = sub['job']['job_id']
        assert client.wait_state(jid, {'completed'})['state'] == 'completed'
        assert client.call('sys.shutdown', {}) == {}

    vis_path = ws / 'v1' / 'runs' / sid1 / 'jobs' / jid / 'visibility.json'
    db_path = ws / 'v1' / 'history.sqlite3'

    with desktop_worker(ws, f'{uuid4()}-6102') as (client, _ex):
        client.call('protocol.hello', HELLO)
        item = client.call('history.list', {'visibility': 'visible'})['items'][0]
        h = client.call('history.set_hidden', {'job_id': jid, 'hidden': True, 'row_version': item['row_version']})
        v_hidden = h['row_version']
        orig_vis = vis_path.read_bytes()
        assert json.loads(orig_vis) == {
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': True, 'row_version': v_hidden,
        }

        # 1. Same-version identical value -> idempotent rebuild succeeds and preserves hidden=True.
        assert client.call('history.rebuild', {}) == {'entries': 1, 'attempts': 1, 'skipped': 0}
        assert client.call('history.list', {'visibility': 'hidden'})['total'] == 1

        # 2. Same-version opposite value (DB True vs file False) -> history.visibility_corrupt, stays hidden!
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': False, 'row_version': v_hidden,
        }).encode('utf-8'))
        e1 = client.response(client.send('history.rebuild', {}))['error']
        assert e1['data']['code'] == 'history.visibility_corrupt'
        assert client.call('history.list', {'visibility': 'visible'})['total'] == 0
        hid = client.call('history.list', {'visibility': 'hidden'})['items'][0]
        assert hid['hidden'] is True and hid['row_version'] == v_hidden

        # 3. Older file version (row_version < DB) -> DB newer version wins.
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': False, 'row_version': v_hidden - 1,
        }).encode('utf-8'))
        assert client.call('history.rebuild', {}) == {'entries': 1, 'attempts': 1, 'skipped': 0}
        hid = client.call('history.list', {'visibility': 'hidden'})['items'][0]
        assert hid['hidden'] is True and hid['row_version'] == v_hidden

        # 4. Valid strictly higher file version -> higher version wins (unhides cleanly).
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': False, 'row_version': v_hidden + 1,
        }).encode('utf-8'))
        assert client.call('history.rebuild', {}) == {'entries': 1, 'attempts': 1, 'skipped': 0}
        vis_item = client.call('history.list', {'visibility': 'visible'})['items'][0]
        assert vis_item['hidden'] is False and vis_item['row_version'] == v_hidden + 1

        # 5. Reverse same-version conflict (DB False vs file True at same version) -> history.visibility_corrupt!
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': True, 'row_version': v_hidden + 1,
        }).encode('utf-8'))
        e2 = client.response(client.send('history.rebuild', {}))['error']
        assert e2['data']['code'] == 'history.visibility_corrupt'
        vis_item2 = client.call('history.list', {'visibility': 'visible'})['items'][0]
        assert vis_item2['hidden'] is False and vis_item2['row_version'] == v_hidden + 1

        # Restore file to match current DB state before shutdown.
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': False, 'row_version': v_hidden + 1,
        }).encode('utf-8'))
        assert client.call('sys.shutdown', {}) == {}

    # 6. Same-version conflict involving pending hidden_intents -> rebuild AND direct restart MUST reject
    #    in BOTH directions while leaving entries, hidden_intents, and visibility.json untouched!
    def _db_vis_snap():
        c = sqlite3.connect(str(db_path))
        try:
            return (
                c.execute('SELECT hidden, row_version FROM entries WHERE root_job_id = ?', (jid,)).fetchone(),
                c.execute('SELECT target_hidden, target_row_version FROM hidden_intents WHERE root_job_id = ?', (jid,)).fetchone(),
            )
        finally:
            c.close()

    def _inject_intent(target_hidden: int, target_ver: int):
        c = sqlite3.connect(str(db_path))
        try:
            c.execute(
                'INSERT OR REPLACE INTO hidden_intents (root_job_id, target_hidden, target_row_version, created_utc) VALUES (?, ?, ?, ?)',
                (jid, target_hidden, target_ver, utc_now()),
            )
            c.commit()
        finally:
            c.close()

    def _write_vis(flag: bool, ver: int):
        vis_path.write_bytes(json.dumps({
            'format': 'tm1.history-visibility/1', 'root_job_id': jid, 'hidden': flag, 'row_version': ver,
        }).encode('utf-8'))

    def _run_startup_subprocess(sid_suffix: str) -> subprocess.CompletedProcess:
        sid = f'{uuid4()}-{sid_suffix}'
        library = os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION')
        return subprocess.run(
            [
                sys.executable, str(ROOT / 'main.py'), 'worker',
                *(['--native-library', library] if library else []),
                '--job-store', str(ws / 'v1' / 'runs' / sid / 'jobs'),
                '--desktop-workspace', str(ws),
                '--desktop-session', sid,
            ],
            input=b'', capture_output=True, check=False,
        )

    # Direction A: entries=(0, v+1), intent=(1, v+2), file=(0, v+2) -> rebuild & direct restart refuse!
    next_ver = v_hidden + 2
    _inject_intent(1, next_ver)
    _write_vis(False, next_ver)
    snap_before_a = _db_vis_snap()
    file_before_a = vis_path.read_bytes()
    with pytest.raises(ProtocolError) as err_a:
        HistoryStore(ws, f'{uuid4()}-6103', _fake_fp())
    assert err_a.value.data['code'] == 'history.visibility_corrupt'
    assert _db_vis_snap() == snap_before_a and vis_path.read_bytes() == file_before_a
    p_a = _run_startup_subprocess('61031')
    assert p_a.returncode != 0
    assert _db_vis_snap() == snap_before_a and vis_path.read_bytes() == file_before_a

    # Repair A with same-version matching value -> startup replays cleanly and clears intent!
    _write_vis(True, next_ver)
    with desktop_worker(ws, f'{uuid4()}-6104') as (client, _ex):
        client.call('protocol.hello', HELLO)
        hid = client.call('history.list', {'visibility': 'hidden'})['items'][0]
        assert hid['hidden'] is True and hid['row_version'] == next_ver
        assert client.call('sys.shutdown', {}) == {}
    assert _db_vis_snap() == ((1, next_ver), None)

    # Direction B: entries=(1, v+2), intent=(0, v+3), file=(1, v+3) -> direct restart refuses (never unhides)!
    rev_ver = v_hidden + 3
    _inject_intent(0, rev_ver)
    _write_vis(True, rev_ver)
    snap_before_b = _db_vis_snap()
    file_before_b = vis_path.read_bytes()
    with pytest.raises(ProtocolError) as err_b:
        HistoryStore(ws, f'{uuid4()}-6105', _fake_fp())
    assert err_b.value.data['code'] == 'history.visibility_corrupt'
    assert _db_vis_snap() == snap_before_b and vis_path.read_bytes() == file_before_b
    p_b = _run_startup_subprocess('61051')
    assert p_b.returncode != 0
    assert _db_vis_snap() == snap_before_b and vis_path.read_bytes() == file_before_b

    # Higher-version file (hidden=True, rev_ver+1) overrides older pending intent (0, rev_ver) without clobbering file!
    _write_vis(True, rev_ver + 1)
    with desktop_worker(ws, f'{uuid4()}-6106') as (client, _ex):
        client.call('protocol.hello', HELLO)
        hid = client.call('history.list', {'visibility': 'hidden'})['items'][0]
        assert hid['hidden'] is True and hid['row_version'] == rev_ver + 1
        assert client.call('sys.shutdown', {}) == {}
    assert json.loads(vis_path.read_bytes())['hidden'] is True
    assert json.loads(vis_path.read_bytes())['row_version'] == rev_ver + 1

    # Missing file with valid pending intent -> startup republishes file and applies intent cleanly!
    final_ver = rev_ver + 2
    _inject_intent(0, final_ver)
    vis_path.unlink()
    with desktop_worker(ws, f'{uuid4()}-6107') as (client, _ex):
        client.call('protocol.hello', HELLO)
        vis_item = client.call('history.list', {'visibility': 'visible'})['items'][0]
        assert vis_item['hidden'] is False and vis_item['row_version'] == final_ver
        assert vis_path.is_file() and json.loads(vis_path.read_bytes())['row_version'] == final_ver
        assert db_path.is_file()
        assert client.call('sys.shutdown', {}) == {}


def test_c11_m3_r2_and_m5_3d_real_process_security(tmp_path: Path):
    """Real 3D dual-process regression for M3-R2 (overflow/inconsistent/non-finite/oversize) and M5 (post-open swaps)."""
    ws = tmp_path / '隔离 3D 工作区'
    ws.mkdir()
    cfg = json.loads((ROOT / 'examples/cases/air_3d.json').read_text(encoding='utf-8'))
    req = str(uuid4())
    sid1 = f'{uuid4()}-7101'
    params = {
        'request_id': req, 'kind': 'full', 'config': cfg, 'resolved': cfg,
        'source': {'kind': 'template', 'id': 'air-3d', 'label': '3D'},
    }

    with desktop_worker(ws, sid1) as (client, _ex):
        hello = client.call('protocol.hello', HELLO)
        assert 'job.submit' not in hello['operations']
        sub = client.call('history.submit', params)
        jid = sub['job']['job_id']
        assert client.wait_state(jid, {'completed'})['state'] == 'completed'
        assert client.call('sys.shutdown', {}) == {}

    hfile = ws / 'v1' / 'runs' / sid1 / 'jobs' / jid / 'history.json'
    out_dir = ws / 'v1' / 'runs' / sid1 / f'run-{req}'
    res_file = out_dir / 'results.h5'
    met_file = out_dir / 'metrics.json'
    rid = json.loads(met_file.read_bytes())['source_result_id']
    db_path = ws / 'v1' / 'history.sqlite3'

    with desktop_worker(ws, f'{uuid4()}-7102') as (client, ex_root):
        token = client.call('protocol.hello', HELLO)['field_exchange_session']
        item = client.call('history.list', {'visibility': 'visible'})['items'][0]
        ref = {'job_id': jid, 'row_version': item['row_version']}

        def call_code_or_result(op: str, payload: dict):
            reply = client.response(client.send(op, payload))
            if 'error' in reply:
                return reply['error']['data']['code']
            return reply['result']

        export_specs = (
            ('result.export_field_block', {'job_id': jid, 'expected_result_id': rid}),
            ('result.export_field_group', {'job_id': jid, 'expected_result_id': rid, 'group': 'pressure'}),
            ('result.export_surface_mesh', {'job_id': jid, 'expected_result_id': rid, 'phase': 'S', 'field': 'Ts', 'detail': 'low'}),
        )

        def run_exports(order=(0, 1, 2)):
            out = []
            for idx in order:
                op, payload = export_specs[idx]
                res = call_code_or_result(op, payload)
                if isinstance(res, str):
                    out.append(res)
                    continue
                buf = (ex_root / token / f"{res['resource_id']}.bin").read_bytes()
                out.append((len(buf), hashlib.sha256(buf).hexdigest()[:12]))
                assert client.call('result.release_block', {'resource_id': res['resource_id']}) == {'released': True}
            assert not list((ex_root / token).glob('*.bin'))
            return out

        # Before open: all 3 exports return job.not_found.
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']

        # Clean open & capture baseline (size, sha256) for all 3 exports.
        opened = client.call('history.open', ref)
        assert opened['inlets_k'] == [422.0, 322.0] and opened['result_id'] == rid
        baseline = run_exports()
        assert all(isinstance(entry, tuple) for entry in baseline)

        # --- M3-R2 & M3-R3a: absent, 1e400 overflow, inconsistent inlets_k, bad source/config,
        #     oversize response, AND structurally valid tampering against request_digest ---
        orig_h = hfile.read_bytes()
        try:
            for case in (
                'absent', 'overflow', 'inconsistent', 'bad_source', 'bad_config', 'oversize',
                'tamper_config_valid', 'tamper_source_valid', 'tamper_resolved_and_inlets_valid',
            ):
                rec = json.loads(orig_h)
                if case == 'absent':
                    del rec['inlets_k']
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'overflow':
                    rec['inlets_k'][0] = 'OVERFLOW_SENTINEL'
                    raw = json.dumps(rec).replace('"OVERFLOW_SENTINEL"', '1e400').encode('utf-8')
                elif case == 'inconsistent':
                    rec['inlets_k'][0] = 520.0
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'bad_source':
                    rec['source'] = {'kind': 'unknown', 'label': 'x'}
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'bad_config':
                    del rec['config']['fluid_A']
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'tamper_config_valid':
                    rec['config']['fluid_A']['T_in_K'] = 520.0
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'tamper_source_valid':
                    rec['source'] = {'kind': 'template', 'id': 'shanghai-3d', 'label': 'other'}
                    rec['label'] = 'other'
                    raw = json.dumps(rec).encode('utf-8')
                elif case == 'tamper_resolved_and_inlets_valid':
                    rec['resolved']['fluid_A']['T_in_K'] = 520.0
                    rec['inlets_k'][0] = 520.0
                    raw = json.dumps(rec).encode('utf-8')
                else:
                    # Fits under 16 MiB file cap, overflows 16 MiB JSON-RPC frame budget after response wrapping.
                    rec['grid_summary'] = {'pad': ''}
                    base_len = len(json.dumps(rec, separators=(',', ':')).encode('utf-8'))
                    rec['grid_summary']['pad'] = 'w' * (16 * 1024 * 1024 - 2048 - base_len)
                    raw = json.dumps(rec, separators=(',', ':')).encode('utf-8')
                    assert len(raw) < 16 * 1024 * 1024
                hfile.write_bytes(raw)
                assert call_code_or_result('history.open', ref) == 'history.invalid', case
                if case != 'oversize':
                    assert call_code_or_result('history.parameters', ref) == 'history.invalid', case
                assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found'], case
        finally:
            hfile.write_bytes(orig_h)

        # --- M3-R3b: protocol-level early rejection of history.open revokes prior auth in FIFO order ---
        from tm1.applications.protocol.framing import encode as encode_frame

        # 1. Missing required row_version -> protocol.invalid_arguments AND revokes prior auth.
        assert client.call('history.open', ref)['result_id'] == rid
        assert call_code_or_result('history.open', {'job_id': jid}) == 'protocol.invalid_arguments'
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']

        # 2. Unknown extra key -> protocol.invalid_arguments AND revokes prior auth.
        assert client.call('history.open', ref)['result_id'] == rid
        assert call_code_or_result('history.open', {**ref, 'extra': True}) == 'protocol.invalid_arguments'
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']

        # 3. Pipelined sequence on wire: valid open -> invalid open (missing row_version) -> export /0
        #    MUST execute in strict FIFO order on Service thread so export /0 gets job.not_found!
        id1, id2, id3 = 'pipe-open-1', 'pipe-bad-open-2', 'pipe-exp-3'
        client.process.stdin.write(
            encode_frame({'jsonrpc': '2.0', 'id': id1, 'method': 'history.open', 'params': ref})
            + encode_frame({'jsonrpc': '2.0', 'id': id2, 'method': 'history.open', 'params': {'job_id': jid}})
            + encode_frame({'jsonrpc': '2.0', 'id': id3, 'method': 'result.export_field_block', 'params': {'job_id': jid, 'expected_result_id': rid}})
        )
        client.process.stdin.flush()
        replies = {}
        for _ in range(3):
            msg = client.read_frame()
            replies[msg['id']] = msg
        assert 'result' in replies[id1] and replies[id1]['result']['result_id'] == rid
        assert replies[id2]['error']['data']['code'] == 'protocol.invalid_arguments'
        assert replies[id3]['error']['data']['code'] == 'job.not_found'
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']

        # 4. Early-rejected history.open WITHOUT recognizable job_id must NOT disturb an existing valid auth!
        assert client.call('history.open', ref)['result_id'] == rid
        assert call_code_or_result('history.open', {}) == 'protocol.invalid_arguments'
        assert call_code_or_result('history.open', {'job_id': 12345}) == 'protocol.invalid_arguments'
        assert run_exports() == baseline

        # M3-R2: nested non-finite float in SQLite entries.q_value -> history.invalid and zero authorization!
        c_db = sqlite3.connect(str(db_path))
        orig_q = c_db.execute('SELECT q_value FROM entries WHERE root_job_id = ?', (jid,)).fetchone()[0]
        try:
            c_db.execute('UPDATE entries SET q_value = 9e999 WHERE root_job_id = ?', (jid,))
            c_db.commit()
            assert call_code_or_result('history.open', ref) == 'history.invalid'
            assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']
        finally:
            c_db.execute('UPDATE entries SET q_value = ? WHERE root_job_id = ?', (orig_q, jid))
            c_db.commit()
            c_db.close()

        # Restoring evidence allows clean reopen and exact baseline exports.
        assert client.call('history.open', ref)['result_id'] == rid
        assert run_exports() == baseline

        # --- M5: Post-authorization swaps WITHOUT calling history.open again ---
        # Rotate first-hit export across /0 (0), /1 (1), and 03 (2) for results.h5, metrics.json, and parent dir!
        ext_dir = tmp_path / 'external-vault'
        ext_dir.mkdir()

        # 5a. Swap results.h5 -> external symlink; hit /0 first -> rejected + revoked -> /1, 03 get job.not_found.
        ext_res = ext_dir / 'moved-results.h5'
        res_file.rename(ext_res)
        try:
            os.symlink(ext_res, res_file)
            assert run_exports((0, 1, 2)) == ['history.path_invalid', 'job.not_found', 'job.not_found']
        finally:
            if res_file.is_symlink():
                res_file.unlink()
            ext_res.rename(res_file)
        # Still revoked even after file restored until explicitly re-opened!
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']
        assert client.call('history.open', ref)['result_id'] == rid
        assert run_exports() == baseline

        # 5b. Hardlink on results.h5 -> rejected + revoked on /1 first!
        hard_res = ext_dir / 'hard-results.h5'
        os.link(res_file, hard_res)
        try:
            assert run_exports((1, 2, 0)) == ['history.path_invalid', 'job.not_found', 'job.not_found']
        finally:
            hard_res.unlink()
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']
        assert client.call('history.open', ref)['result_id'] == rid
        assert run_exports() == baseline

        # 5c. Swap metrics.json -> external symlink; hit /1 first -> rejected + revoked!
        ext_met = ext_dir / 'moved-metrics.json'
        met_file.rename(ext_met)
        try:
            os.symlink(ext_met, met_file)
            assert run_exports((1, 0, 2)) == ['history.path_invalid', 'job.not_found', 'job.not_found']
        finally:
            if met_file.is_symlink():
                met_file.unlink()
            ext_met.rename(met_file)
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']
        assert client.call('history.open', ref)['result_id'] == rid
        assert run_exports() == baseline

        # 5d. Swap parent run directory (run-<req>) -> external directory symlink; hit 03 first -> rejected + revoked!
        ext_run = ext_dir / 'moved-run-dir'
        out_dir.rename(ext_run)
        try:
            os.symlink(ext_run, out_dir, target_is_directory=True)
            assert run_exports((2, 0, 1)) == ['history.path_invalid', 'job.not_found', 'job.not_found']
        finally:
            if out_dir.is_symlink():
                out_dir.unlink()
            ext_run.rename(out_dir)
        assert run_exports() == ['job.not_found', 'job.not_found', 'job.not_found']
        assert client.call('history.open', ref)['result_id'] == rid
        assert run_exports() == baseline

        assert not list((ex_root / token).glob('*.bin'))
        assert client.call('sys.shutdown', {}) == {}


def _verify_sealed_parent(client, ws, job, version, parent):
    ref = {'job_id': job, 'row_version': version}

    def rejected(key):
        response = client.call('history.resume_check', ref)
        assert not response['allowed'] and key in response['mismatches'], response
        reply = client.response(client.send('history.submit', {
            'request_id': str(uuid4()), 'kind': 'resume',
            'parent_job_id': job, 'parent_row_version': version,
        }))['error']['data']
        assert reply['code'] == 'history.resume_rejected' and key in reply['details']['mismatches']

    # Keep a second link in the fixture and restore the original bytes to a new file.
    case = parent / 'case.h5'
    held = ws / 'case-copy.h5'
    held.hardlink_to(case)
    rejected('path')
    case.rename(ws / 'case-link.h5')
    case.write_bytes(held.read_bytes())
    # Change the run state and its index digest together to reach the state check.
    run = parent / 'run.json'
    original = run.read_bytes()
    with sqlite3.connect(ws / 'v1' / 'history.sqlite3') as db:
        old, = db.execute('SELECT checkpoint_meta_json FROM attempts WHERE job_id=?', (job,)).fetchone()
        update = 'UPDATE attempts SET checkpoint_meta_json=? WHERE job_id=?'
        meta = json.loads(old)
        meta.pop('checkpoint_sha256')
        db.execute(update, (compact(meta), job))
        db.commit()
        rejected('tampered.checkpoint_sha256')
        run.write_bytes(compact({**json.loads(original), 'state': 'completed'}).encode())
        meta = json.loads(old)
        meta['run_sha256'] = hashlib.sha256(run.read_bytes()).hexdigest()
        db.execute(update, (compact(meta), job))
        db.commit()
        rejected('run.state')
        run.write_bytes(original)
        db.execute(update, (old, job))
    assert client.call('history.resume_check', ref)['allowed']


def test_c11_m3_r3a_mass_flow_and_cross_restart_resume_binding(tmp_path: Path):
    """Verify legitimate mass-flow resolution (config != resolved) and cross-restart resume binding + tamper rejection."""
    ws = tmp_path / 'mass resume ws'
    ws.mkdir()
    commit = 'b' * 40

    # 1. Legitimate mass-flow config (config uses mass_flow_kg_s, resolved uses solved u_mps).
    cfg_mf = _fast_2d_config()
    cfg_mf['geometry']['Lz_m'] = 0.042
    res_mf = json.loads(json.dumps(cfg_mf))
    cfg_mf['fluid_A'].pop('u_mps', None)
    cfg_mf['fluid_A']['mass_flow_kg_s'] = 0.025
    assert cfg_mf != res_mf
    req_mf = str(uuid4())
    sid1 = f'{uuid4()}-8101'
    with desktop_worker(ws, sid1, engine_commit=commit) as (client, _ex):
        client.call('protocol.hello', HELLO)
        sub_mf = client.call('history.submit', {
            'request_id': req_mf, 'kind': 'full', 'config': cfg_mf, 'resolved': res_mf,
            'source': {'kind': 'template', 'id': 'air-2d', 'label': '质量流量 2D'},
        })
        jid_mf = sub_mf['job']['job_id']
        assert client.wait_state(jid_mf, {'completed'})['state'] == 'completed'

        # 2. Submit a 3D run large enough to pause mid-run, pause it, and wait for paused state.
        cfg_3d = json.loads((ROOT / 'examples/cases/air_3d.json').read_text(encoding='utf-8'))
        cfg_3d['solver'] = {'Nx': 48, 'Ny': 24, 'Nz': 24}
        req_3d = str(uuid4())
        sub_3d = client.call('history.submit', {
            'request_id': req_3d, 'kind': 'full', 'config': cfg_3d, 'resolved': cfg_3d,
            'source': {'kind': 'template', 'id': 'air-3d', 'label': '暂停续算 3D'},
        })
        jid_p = sub_3d['job']['job_id']
        assert client.wait_state(jid_p, {'running'}, timeout=30)['state'] == 'running'
        client.call('job.pause', {'job_id': jid_p})
        paused_snap = client.wait_state(jid_p, {'paused', 'completed', 'failed'}, timeout=60)
        assert paused_snap['state'] == 'paused', paused_snap
        assert client.call('sys.shutdown', {}) == {}

    # Session 2 (same engine_commit): open mass-flow run, verify resume_check + cross-restart resume to completed!
    sid2 = f'{uuid4()}-8102'
    with desktop_worker(ws, sid2, engine_commit=commit) as (client, ex_root):
        token = client.call('protocol.hello', HELLO)['field_exchange_session']
        items = {it['job_id']: it for it in client.call('history.list', {'visibility': 'visible'})['items']}
        mf_ref = {'job_id': jid_mf, 'row_version': items[jid_mf]['row_version']}
        opened_mf = client.call('history.open', mf_ref)
        assert opened_mf['config']['fluid_A']['mass_flow_kg_s'] == 0.025
        assert opened_mf['resolved']['fluid_A']['u_mps'] == res_mf['fluid_A']['u_mps']
        params_mf = client.call('history.parameters', mf_ref)
        assert params_mf['config']['fluid_A']['mass_flow_kg_s'] == 0.025
        blk = client.call('result.export_field_block', {'job_id': jid_mf, 'expected_result_id': opened_mf['result_id']})
        assert client.call('result.release_block', {'resource_id': blk['resource_id']}) == {'released': True}

        # Check & execute cross-restart resume for paused 3D entry.
        p_ver = items[jid_p]['row_version']
        chk = client.call('history.resume_check', {'job_id': jid_p, 'row_version': p_ver})
        assert chk['allowed'] is True, chk
        parent = ws / 'v1' / 'runs' / sid1 / f'run-{req_3d}'
        _verify_sealed_parent(client, ws, jid_p, p_ver, parent)
        res_sub = client.call('history.submit', {
            'request_id': str(uuid4()), 'kind': 'resume',
            'parent_job_id': jid_p, 'parent_row_version': p_ver,
        })
        assert res_sub['created'] is True and res_sub['number'] == items[jid_p]['number'] and res_sub['attempt_no'] == 2
        jid_r = res_sub['job']['job_id']
        if os.name == 'nt':
            # Keep the inputs read-only until the new attempt settles.
            for name in ('run.json', 'checkpoint.h5', 'case.h5'):
                with pytest.raises(PermissionError), (parent / name).open('r+b'):
                    pass
        assert client.wait_state(jid_r, {'completed', 'failed', 'cancelled'}, timeout=120)['state'] == 'completed'
        assert not list((ex_root / token).glob('*.bin'))
        assert client.call('sys.shutdown', {}) == {}

    # Session 3: verify resumed attempt opens cleanly AND tampering its inherited config fails against root digest!
    resumed_hfile = ws / 'v1' / 'runs' / sid2 / 'jobs' / jid_r / 'history.json'
    with desktop_worker(ws, f'{uuid4()}-8103', engine_commit=commit) as (client, ex_root):
        token = client.call('protocol.hello', HELLO)['field_exchange_session']
        items3 = {it['job_id']: it for it in client.call('history.list', {'visibility': 'visible'})['items']}
        r_ref = {'job_id': jid_r, 'row_version': items3[jid_r]['row_version']}
        opened_r = client.call('history.open', r_ref)
        rid_r = opened_r['result_id']
        assert opened_r['inlets_k'] == [422.0, 322.0]
        params_r = client.call('history.parameters', r_ref)
        assert params_r['config']['fluid_A']['T_in_K'] == 422.0
        blk_r = client.call('result.export_field_block', {'job_id': jid_r, 'expected_result_id': rid_r})
        assert client.call('result.release_block', {'resource_id': blk_r['resource_id']}) == {'released': True}

        # Tamper resumed attempt's inherited config -> MUST fail against root request_digest and revoke auth!
        orig_rh = resumed_hfile.read_bytes()
        try:
            doc = json.loads(orig_rh)
            doc['config']['fluid_A']['T_in_K'] = 520.0
            resumed_hfile.write_bytes(json.dumps(doc).encode('utf-8'))
            e_open = client.response(client.send('history.open', r_ref))['error']
            e_par = client.response(client.send('history.parameters', r_ref))['error']
            assert e_open['data']['code'] == 'history.invalid'
            assert e_par['data']['code'] == 'history.invalid'
            for op, payload in (
                ('result.export_field_block', {'job_id': jid_r, 'expected_result_id': rid_r}),
                ('result.export_field_group', {'job_id': jid_r, 'expected_result_id': rid_r, 'group': 'pressure'}),
                ('result.export_surface_mesh', {'job_id': jid_r, 'expected_result_id': rid_r, 'phase': 'S', 'field': 'Ts', 'detail': 'low'}),
            ):
                e = client.response(client.send(op, payload))['error']
                assert e['data']['code'] == 'job.not_found'
        finally:
            resumed_hfile.write_bytes(orig_rh)
        assert not list((ex_root / token).glob('*.bin'))
        assert client.call('sys.shutdown', {}) == {}


@pytest.mark.windows_only
@pytest.mark.skipif(sys.platform != 'win32', reason='Windows DLL search path')
def test_long_run_directory_loads_the_pinned_solver(tmp_path):
    from tm1.cpp_interface import extensions

    published = extensions.load('solver', os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    name = published.path.name
    # A 251-character image path can exceed MAX_PATH during dependency search.
    padding = max(1, 251 - len(str(tmp_path / name)) - 1)
    folder = tmp_path / ('r' * padding)
    folder.mkdir()
    image = folder / name
    shutil.copyfile(published.path, image)
    probe = """
from pathlib import Path
import sys
from tm1.cpp_interface import extensions
p = Path(sys.argv[1])
library = extensions.load('solver', p)
assert library.path == p.resolve()
assert library.sha256 == sys.argv[2]
assert library.module.BUILD_ID == sys.argv[3]
"""
    subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', probe, str(image),
                    published.sha256, published.module.BUILD_ID], check=True, cwd=ROOT / 'src')
