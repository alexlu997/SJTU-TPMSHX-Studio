import json
import os
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker import compute_settings as cs
from tm1.applications.worker.history_store import HistoryStore, _full_request_digest
from tm1.applications.worker.job_store import JobStore, TERMINAL, publish
from .client import HELLO, ROOT
from .test_p2c_history_store import _fake_fp, _fast_2d_config, desktop_worker


def test_auto_thresholds(monkeypatch):
    monkeypatch.setattr(os, 'cpu_count', lambda: 24)
    monkeypatch.setattr(os, 'process_cpu_count', lambda: 18, raising=False)
    for shape, limit in [((500, 500, 1), 1), ((43, 3, 127), 1), ((32, 32, 16), 8),
                         ((53, 24, 24), 8), ((257, 17, 15), 8), ((64, 64, 16), 16), ((200, 50, 50), 18)]:
        solver = dict(zip(('Nx', 'Ny', 'Nz'), shape, strict=True))
        assert cs.desktop_cpu_limit(dict(solver=solver)) == limit
    monkeypatch.setattr(os, 'cpu_count', lambda: 64)
    monkeypatch.setattr(os, 'process_cpu_count', lambda: 64, raising=False)
    for shape, limit in [((500, 500, 1), 1), ((32, 32, 16), 8), ((64, 64, 16), 16),
                         ((64, 64, 64), 64), ((200, 50, 50), 64)]:
        solver = dict(zip(('Nx', 'Ny', 'Nz'), shape, strict=True))
        assert cs.desktop_cpu_limit(dict(solver=solver)) == limit
    monkeypatch.setattr(os, 'cpu_count', lambda: 48)
    monkeypatch.setattr(os, 'process_cpu_count', lambda: 48, raising=False)
    assert cs.desktop_cpu_limit(dict(solver=dict(Nx=200, Ny=50, Nz=50))) == 48
    assert cs.desktop_cpu_limit(dict(solver=dict(Nx=64, Ny=64, Nz=16))) == 16
    monkeypatch.setattr(os, 'process_cpu_count', lambda: 6)
    assert cs.desktop_cpu_limit(dict(solver=solver)) == 6


def _submit():
    return dict(kind='full', config=_fast_2d_config(), request_id=str(uuid4()),
                source=dict(kind='file', label='air.json'))


def test_thread_preview_matches_freeze_and_checks_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, 'available_threads', lambda: 12)
    history = HistoryStore(tmp_path, f'{uuid4()}-1', _fake_fp())
    service = SimpleNamespace(history=history)
    try:
        for mode in ('auto', 'manual'):
            if mode == 'manual':
                cs.compute_settings(service, action='save', expected_revision=0,
                                    choice=dict(mode='manual', threads=9))
            before = cs.compute_settings(service, action='read')
            for nx, ny, nz in [(500, 500, 1), (17, 17, 17), (32, 32, 16), (64, 64, 16)]:
                cfg = dict(solver=dict(Nx=nx, Ny=ny, Nz=nz))
                expected, _ = cs.freeze_compute(service, cfg, None, None)
                preview = cs.compute_settings(service, action='preview', cell_count=nx*ny*nz,
                                              dimension=2 if nz == 1 else 3)
                assert preview == dict(effective_threads=expected, max_threads=12, mode=mode)
            assert cs.compute_settings(service, action='read') == before
        monkeypatch.setattr(cs, 'available_threads', lambda: 8)
        with pytest.raises(ProtocolError) as error:
            cs.compute_settings(service, action='preview', cell_count=500000, dimension=3)
        assert error.value.data['code'] == 'history.cpu_unavailable'
    finally:
        history.close()


def test_settings_runtime_and_replay(tmp_path):
    sid = f'{uuid4()}-1'
    sub = _submit()
    op = 'history.compute_settings'
    with desktop_worker(tmp_path, sid) as (client, _):
        assert op in client.call('protocol.hello', HELLO)['operations']
        view = client.call(op, dict(action='read'))
        assert view == dict(revision=0, choice=dict(mode='auto'), max_threads=cs.available_threads(),
                            auto_threads=cs.available_threads(), cpu_limit=cs.available_threads(), policy_version=1)
        save = dict(action='save', expected_revision=0, choice=dict(mode='manual', threads=1))
        peek = dict(action='preview', cell_count=500000, dimension=3)
        assert client.call(op, peek) == dict(mode='auto', max_threads=cs.available_threads(),
                                             effective_threads=cs.available_threads())
        for bad in [dict(action='read', choice={}), dict(action='save'), dict(save, expected_revision=False),
                    dict(peek, dimension=1), dict(peek, dimension=3.0), dict(peek, choice={}),
                    *(dict(peek, cell_count=v) for v in (False, 0, 123.0, -1, 2**64)),
                    dict(save, choice=dict(mode='auto', threads=1)),
                    *(dict(save, choice=dict(mode='manual', threads=v)) for v in (False, 0, 1.5, '1', -1, 65))]:
            assert client.response(client.send(op, bad))['error']['data']['code'] == 'protocol.invalid_arguments'
        assert client.call(op, save)['revision'] == 1
        assert client.call(op, peek) == dict(mode='manual', max_threads=cs.available_threads(), effective_threads=1)
        assert client.response(client.send(op, save))['error']['data']['code'] == 'history.conflict'
        assert client.call(op, dict(save, expected_revision=1))['revision'] == 1
        job = client.call('history.submit', sub)['job']
        jid = job['job_id']
        assert job['runtime']['mode'] == 'manual'
        assert job['runtime']['stage'] == 'preparing'
        assert client.call(op, dict(save, expected_revision=1, choice=dict(mode='auto')))['revision'] == 2
        assert not client.call('history.submit', sub)['created']
        conflict = dict(sub, compute_meta=dict(mode='auto', policy_version=1))
        assert client.response(client.send('history.submit', conflict))['error']['data']['code'] == 'job.idempotency_conflict'
        bad_auto = dict(sub, cpu_limit=16, compute_meta=dict(mode='auto', policy_version=1))
        assert client.response(client.send('history.submit', bad_auto))['error']['data']['code'] == 'protocol.invalid_arguments'
        completed = client.wait_state(jid, TERMINAL)
        assert completed['state'] == 'completed', completed
        rt = completed['runtime']
        assert rt['job_id'] == jid and rt['attempt_no'] == 1 and rt['stage'] == 'completed'
        assert rt['mode'] == 'manual' and rt['effective_threads'] == rt['cpu_limit'] == 1
        assert rt['solve_ms'] > 0 and rt['postprocess_ms'] > 0 and rt['ready_age_ms'] >= 0
        assert client.call('job.status', dict(job_id=jid))['runtime']['ready_age_ms'] >= rt['ready_age_ms']
        for action in ('pause', 'cancel'):
            response = client.call('job.' + action, dict(job_id=jid))
            assert response['state'] == 'completed' and response['last_seq'] == completed['last_seq']
            assert not response['pause_requested'] and not response['cancel_requested']
            assert response['runtime']['ready_age_ms'] >= rt['ready_age_ms']
        folder = tmp_path / 'v1' / 'runs' / sid
        for path in [folder / 'jobs' / jid / 'history.json', folder / ('run-' + sub['request_id']) / 'metrics.json']:
            assert 'ready_age_ms' not in path.read_text(encoding='utf-8')
        client.call('sys.shutdown', {})
    with desktop_worker(tmp_path, f'{uuid4()}-2') as (client, _):
        client.call('protocol.hello', HELLO)
        assert client.call(op, dict(action='read'))['revision'] == 2
        assert not client.call('history.submit', sub)['created']
        assert client.call('history.rebuild', {})['attempts'] == 1
        client.call('sys.shutdown', {})


def test_resources_and_rebuild_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(cs.os, 'cpu_count', lambda: 16)
    monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 16, raising=False)
    sid = f'{uuid4()}-1'
    history = HistoryStore(tmp_path, sid, _fake_fp())
    try:
        jobs = history.session_dir(sid) / 'jobs'
        jobs.mkdir(parents=True)
        service = SimpleNamespace(history=history, store=JobStore(jobs), spawn=lambda job: None)
        sub = dict(_submit(), cpu_limit=16, compute_meta=dict(mode='manual', policy_version=1))
        for bad in (dict(sub, cpu_limit=True), dict(sub, compute_meta={'mode': 'auto', 'policy_version': True}),
                    dict(sub, compute_meta=None), dict(sub, cpu_limit=65)):
            with pytest.raises(ProtocolError):
                history.submit(service, **bad)
        reply = history.submit(service, **sub)
        jid = reply['job']['job_id']
        monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 8)
        assert history.submit(service, **sub)['created'] is False
        assert history.rebuild()['attempts'] == 1
        assert history._db().execute('SELECT cpu_limit FROM attempts').fetchone()[0] == 16
        for name, key, bad in [('job', 'cpu_limit', 1), ('history', 'cpu_limit', True),
                               ('history', 'compute_meta', None), ('history', 'format', 'tm1.history-record/1'),
                               ('history', 'checkpoint_interval_s', 61), ('job', 'compute_meta', {})]:
            path = jobs / jid / (name + '.json')
            data = json.loads(path.read_text(encoding='utf-8'))
            corrupt = dict(data)
            if bad is None:
                del corrupt[key]
            else:
                corrupt[key] = bad
            publish(path, corrupt)
            with pytest.raises(ProtocolError):
                history.rebuild()
            assert history._db().execute('SELECT cpu_limit FROM attempts').fetchone()[0] == 16
            publish(path, data)
        history._db().execute('UPDATE attempts SET cpu_limit = 1')
        with pytest.raises(ProtocolError):
            history.rebuild()
        path = history.v1_dir / 'compute_settings.json'
        publish(path, {})
        with pytest.raises(ProtocolError):
            cs.compute_settings(service, action='read')
    finally:
        history.close()


def test_legacy_digest_is_required(tmp_path):
    sid = f'{uuid4()}-1'
    history = HistoryStore(tmp_path, sid, _fake_fp())
    try:
        jobs = history.session_dir(sid) / 'jobs'
        jobs.mkdir(parents=True)
        service = SimpleNamespace(history=history, store=JobStore(jobs), spawn=lambda job: None)
        jid = history.submit(service, **_submit())['job']['job_id']
        path = jobs / jid / 'history.json'
        job_path = jobs / jid / 'job.json'
        rec, job = (json.loads(p.read_text(encoding='utf-8')) for p in (path, job_path))
        rec['format'] = 'tm1.history-record/1'
        for key in ('cpu_limit', 'compute_meta', 'checkpoint_interval_s'):
            del rec[key]
        del job['compute_meta'], job['attempt_no']
        publish(path, rec)
        publish(job_path, job)
        with pytest.raises(ProtocolError):
            history.rebuild()
        rec['request_digest'] = _full_request_digest(rec['config'], rec['resolved'], rec['source'],
                                                     cpu_limit=1, checkpoint_interval_s=60, compute_meta=None)
        publish(path, rec)
        history._db().execute('UPDATE attempts SET request_digest = ?', (rec['request_digest'],))
        assert history.rebuild()['attempts'] == 1
    finally:
        history.close()


def test_inherit_across_two_pauses(tmp_path, monkeypatch):
    commit = 'a' * 40
    cfg = json.loads((ROOT / 'examples/cases/air_3d.json').read_text(encoding='utf-8'))
    cfg['solver'] = dict(Nx=64, Ny=32, Nz=32)
    sub = dict(_submit(), config=cfg)
    limit = cs.desktop_cpu_limit(cfg)
    for i in range(3):
        sid = f'{uuid4()}-{i}'
        with desktop_worker(tmp_path, sid, engine_commit=commit) as (client, _):
            client.call('protocol.hello', HELLO)
            if i:
                if i == 1:
                    client.call('history.compute_settings', dict(action='save', expected_revision=0,
                                                                choice=dict(mode='manual', threads=1)))
                assert client.call('history.rebuild', {})['attempts'] == i
                item = client.call('history.list', dict(visibility='visible'))['items'][0]
                sub = dict(kind='resume', request_id=str(uuid4()), parent_job_id=item['job_id'],
                           parent_row_version=item['row_version'])
            job = client.call('history.submit', sub)['job']
            jid = job['job_id']
            assert job['runtime']['mode'] == 'auto' and job['cpu_limit'] == limit
            if i < 2:
                client.call('job.pause', dict(job_id=jid))
            out = client.wait_state(jid, TERMINAL, timeout=120)
            assert out['state'] == ('paused' if i < 2 else 'completed'), out
            assert out['last_seq'] >= job['last_seq']
            assert out['pause_requested'] == (i < 2) and not out['cancel_requested']
            if i == 2:
                outer = out['latest']['outer_iteration']['data']
                assert 1 <= outer['index'] == outer['iteration'] <= outer['max'] == outer['total']
                rows = client.call('history.batch', dict(job_ids=[jid, sub['parent_job_id']]))
                assert list(rows) == [jid] and rows[jid]['attempt_no'] == 3
                assert rows[jid]['root_job_id'] != jid
            assert out['runtime']['stage'] == out['state']
            assert not client.call('history.submit', sub)['created']
            assert ('ready_age_ms' in out['runtime']) == (i == 2)
            client.call('sys.shutdown', {})
        if i == 0 and limit > 1:
            path = tmp_path / 'v1' / 'runs' / sid / 'jobs' / jid / 'history.json'
            saved = json.loads(path.read_text(encoding='utf-8'))
            history = HistoryStore(tmp_path, f'{uuid4()}-8', saved['build_fingerprint'])
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(cs.os, 'process_cpu_count', lambda: limit // 2, raising=False)
                    row = history.list_entries(visibility='visible')['items'][0]
                    check = history.resume_check(jid, row['row_version'])
                    assert not check['allowed'] and check['mismatches'] == ['cpu_limit']
            finally:
                history.close()
    files = sorted((tmp_path / 'v1' / 'runs').glob('*/jobs/*/history.json'),
                   key=lambda path: json.loads(path.read_text(encoding='utf-8'))['attempt_no'])
    assert len(files) == 3
    history = HistoryStore(tmp_path, f'{uuid4()}-4', _fake_fp())
    try:
        for index, key, value in [(0, 'request_digest', 'wrong'), (1, 'parent_job_id', str(uuid4())),
                                  (1, 'request_digest', 'wrong'), (2, 'checkpoint_interval_s', 10),
                                  (2, 'compute_meta', dict(mode='manual', policy_version=1))]:
            path = files[index]
            record = json.loads(path.read_text(encoding='utf-8'))
            publish(path, {**record, key: value})
            with pytest.raises(ProtocolError):
                history.rebuild()
            publish(path, record)
        assert history.rebuild()['attempts'] == 3
    finally:
        history.close()
    with sqlite3.connect(tmp_path / 'v1' / 'history.sqlite3') as conn:
        assert conn.execute('SELECT cpu_limit, checkpoint_interval_s FROM attempts').fetchall() == [(limit, 60)] * 3


def test_frozen_auto_meta_tiers_by_mesh_and_ignores_later_manual_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(cs.os, 'cpu_count', lambda: 16)
    monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 16, raising=False)
    sid = f'{uuid4()}-1'
    history = HistoryStore(tmp_path, sid, _fake_fp())
    try:
        jobs = history.session_dir(sid) / 'jobs'
        jobs.mkdir(parents=True)
        service = SimpleNamespace(history=history, store=JobStore(jobs), spawn=lambda job: None)
        # Switch persisted preference to manual 4 AFTER freezing an auto policy.
        cs.compute_settings(service, action='save', expected_revision=0, choice=dict(mode='manual', threads=4))
        sub_2d = dict(_submit(), compute_meta=dict(mode='auto', policy_version=1))
        reply_2d = history.submit(service, **sub_2d)
        assert reply_2d['job']['cpu_limit'] == 1
        assert history.submit(service, **sub_2d)['created'] is False
        cfg_3d = json.loads((ROOT / 'examples/cases/air_3d.json').read_text(encoding='utf-8'))
        cfg_3d['solver'] = dict(Nx=53, Ny=24, Nz=24)
        sub_3d = dict(_submit(), config=cfg_3d, compute_meta=dict(mode='auto', policy_version=1))
        reply_3d = history.submit(service, **sub_3d)
        assert reply_3d['job']['cpu_limit'] == 8
        with pytest.raises(ProtocolError):
            history.submit(service, **dict(_submit(), compute_meta=dict(mode='manual', policy_version=1)))
        # Reject explicit cpu_limit override in auto mode (P2-4).
        with pytest.raises(ProtocolError):
            history.submit(service, **dict(_submit(), cpu_limit=16, compute_meta=dict(mode='auto', policy_version=1)))
        # Same auto request_id replays cleanly after host capacity drops from 16 to 8 (P2-4).
        cfg_big = json.loads((ROOT / 'examples/cases/air_3d.json').read_text(encoding='utf-8'))
        cfg_big['solver'] = dict(Nx=64, Ny=64, Nz=16)
        sub_auto_big = dict(_submit(), config=cfg_big, compute_meta=dict(mode='auto', policy_version=1))
        first = history.submit(service, **sub_auto_big)
        assert first['created'] is True and first['job']['cpu_limit'] == 16
        monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 8, raising=False)
        replayed = history.submit(service, **sub_auto_big)
        assert replayed['created'] is False and replayed['job']['job_id'] == first['job']['job_id']
        # Saved manual 16 remains readable after capacity drop to 8, while new submissions fail capacity check (P1-5).
        monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 16, raising=False)
        cs.compute_settings(service, action='save', expected_revision=1, choice=dict(mode='manual', threads=16))
        monkeypatch.setattr(cs.os, 'process_cpu_count', lambda: 8, raising=False)
        view = cs.compute_settings(service, action='read')
        assert view['choice'] == {'mode': 'manual', 'threads': 16} and view['max_threads'] == 8 and view['cpu_limit'] == 16
        with pytest.raises(ProtocolError):
            history.submit(service, **_submit())
        saved_auto = cs.compute_settings(service, action='save', expected_revision=2, choice=dict(mode='auto'))
        assert saved_auto['choice'] == {'mode': 'auto'} and saved_auto['cpu_limit'] == 8
    finally:
        history.close()
