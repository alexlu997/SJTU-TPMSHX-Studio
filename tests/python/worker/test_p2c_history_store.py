from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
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


@contextmanager
def desktop_worker(workspace: Path, session_id: str, *, env: dict | None = None):
    store = workspace / 'v1' / 'runs' / session_id / 'jobs'
    ex_root = workspace / 'v1' / 'exchange'
    run_env = {**os.environ, **(env or {}), 'TM1_FIELD_EXCHANGE_ROOT': str(ex_root)}
    args = [
        sys.executable, str(ROOT / 'main.py'), 'worker',
        '--job-store', str(store),
        '--desktop-workspace', str(workspace),
        '--desktop-session', session_id,
    ]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=run_env) as proc:
        client = Client(proc, Catalog(desktop_history=True))
        try:
            yield client, ex_root
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
            assert proc.wait(timeout=15) in (0, 2)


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
        assert latencies_ms[int(0.95 * (len(latencies_ms) - 1))] < 100.0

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
