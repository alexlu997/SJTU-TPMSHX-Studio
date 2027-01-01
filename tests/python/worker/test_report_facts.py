"""Use the real desktop protocol and a fresh process for archive reads."""
import copy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from .client import HELLO, ROOT
from .test_p2c_history_store import _hx_terminal, desktop_worker
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.job_store import publish
from tm1.applications.worker.report_facts import report_facts


@pytest.mark.parametrize('change', ['pressure', 'missing', 'index', 'child', 'partial', 'both'])
def test_readers_require_independent_metrics_digest(tmp_path, change):
    with _hx_terminal(tmp_path) as (service, job, _):
        store = service.history
        store.on_job_settled(job)
        seal = job.directory / 'history.json'
        child = job.directory / 'terminal.json'
        metrics = Path(job.values['outputs']['metrics'])
        db = store._db()
        key = dict(job_id=job.job_id, row_version=db.execute('SELECT row_version FROM entries').fetchone()[0])
        stamp = hashlib.sha256(metrics.read_bytes()).hexdigest()
        assert db.execute('SELECT metrics_sha256 FROM attempts').fetchone()[0] == stamp
        assert report_facts(service, **key)['metrics_sha256'] == stamp
        if change == 'index':
            db.execute('UPDATE attempts SET metrics_sha256=?', ('0' * 64,))
        if change in ('pressure', 'both', 'missing'):
            record = json.loads(seal.read_bytes())
            if change == 'missing':
                del record['terminal_summary']['metrics_sha256']
            else:
                saved = json.loads(metrics.read_bytes())
                saved['metrics']['dP_A']['value'] += 12345
                publish(metrics, saved)
                record['terminal_summary']['metrics_sha256'] = hashlib.sha256(metrics.read_bytes()).hexdigest()
            publish(seal, record)
        if change in ('child', 'partial', 'both'):
            terminal = json.loads(child.read_bytes())
            if change == 'partial':
                del terminal['summary']['run_sha256']
            else:
                terminal['summary']['metrics_sha256'] = '0' * 64 if change == 'child' else hashlib.sha256(metrics.read_bytes()).hexdigest()
            publish(child, terminal)
        before = db.execute('SELECT * FROM attempts').fetchone()
        for read in (lambda: store.open_result(**key), lambda: report_facts(service, **key), store.rebuild,
                     lambda: report_facts(service, **key)):
            with pytest.raises(ProtocolError):
                read()
        assert db.execute('SELECT * FROM attempts').fetchone() == before
        assert store.authorized_snapshot(job.job_id) is None
        assert not list(store.v1_dir.glob('history.sqlite3.backup-*'))


@pytest.mark.parametrize('index,gas', [(0, False), (1, False), (2, False), (0, True)])
def test_facts(tmp_path, index, gas):
    config = json.loads((ROOT/'tests/python/worker/fixtures/templates_ff8fecfe.json').read_text(encoding='utf-8'))[index]['config']
    if gas:
        for side, temp in zip('AB', (350, 320), strict=True):
            config['fluid_'+side].update(type='sco2', T_in_K=temp, P_in_Pa=12e6, u_mps=.3)
        config['solver'].update(Nx=10, Ny=6, max_outer_ltne=2)
    sid, req = f'{uuid4()}-12', str(uuid4())
    with desktop_worker(tmp_path, sid) as (client, _):
        hello = client.call('protocol.hello', HELLO)
        resolved = copy.deepcopy(config)
        if index == 2:
            config['fluid_A']['mass_flow_kg_s'] = 0.02276
            flows = client.call('case.resolve_inlet_flow', dict(config=config, include_mass_flows=False))
            resolved = copy.deepcopy(config)
            resolved['fluid_A']['u_mps'] = flows['u_A_mps']
        args = dict(request_id=req, kind='full', config=config, resolved=resolved,
                    source=dict(kind='report', label='报告算例', id=str(uuid4())))
        if 'history.compute_settings' in hello['operations']:
            view = client.call('history.compute_settings', dict(action='read'))
            args['compute_meta'] = dict(mode=view['choice']['mode'], policy_version=view['policy_version'])
            if view['choice']['mode'] == 'manual':
                args['cpu_limit'] = view['cpu_limit']
        sub = client.call('history.submit', args)
        jid = sub['job']['job_id']
        job = client.wait_state(jid, {'completed', 'failed'})
        assert job['state'] == 'completed', job
        client.call('sys.shutdown', {})
    method = 'history.report_facts'
    with desktop_worker(tmp_path, f'{uuid4()}-13') as (client, exchange):
        client.call('protocol.hello', HELLO)
        assert client.call('history.submit', args)['created'] is False
        item, = client.call('history.list', {'visibility': 'visible'})['items']
        key = dict(job_id=jid, row_version=item['row_version'])
        output = tmp_path/'v1'/'runs'/sid/f'run-{req}'
        metrics = json.loads((output/'metrics.json').read_text(encoding='utf-8'))
        sealed = hashlib.sha256((output/'results.h5').read_bytes()).hexdigest()
        result = client.call(method, dict(key, expected_result_id=metrics['source_result_id'], expected_sha256=sealed))
        assert result['format'] == 'RunFacts/v1' and result['result_sha256'] == sealed
        assert result['root_job_id'] == jid and result['attempt_no'] == 1
        assert result['metrics_sha256'] == hashlib.sha256((output/'metrics.json').read_bytes()).hexdigest()
        assert result['ports']['A'] == config['bc_A']
        assert result['geometry'] == config['geometry']
        assert result['topology'] == config['geometry']['tpms']
        assert result['actual_shape'] == item['actual_shape']
        assert not {'cpu_limit', 'runtime', 'compute_meta', 'checkpoint_interval_s'} & result.keys()
        for side in 'AB':
            assert item['inlet_summary'][side].items() <= result['inlets'][side].items()
            inlet = result['inlets'][side]
            assert inlet['control'] == ('velocity' if inlet['mass_flow_kg_s'] is None else 'mass')
            for field in ('type', 'T_in_K', 'P_in_Pa', 'u_mps'):
                assert inlet[field] == resolved['fluid_'+side][field]
        assert result['inlets']['A']['type'] == config['fluid_A']['type']
        assert result['eligibility'] == metrics['qualification']['design']['status']
        assert result['converged'] == job['summary']['converged']
        assert result['dimension'] == (3 if index == 1 else 2)
        for k, m in result['metrics'].items():
            saved = metrics['metrics'][k]
            assert (m['value'], m['unit'], m['status']) == (saved['value'], saved['spec']['unit'], saved['status'])
        assert result['inlets']['A']['u_mps'] == resolved['fluid_A']['u_mps']
        if index == 2:
            assert result['inlets']['A']['control'] == 'mass' and result['inlets']['A']['mass_flow_kg_s'] == .02276
            assert result['converged'] and not result['applicability_ok'] and result['diagnostics']
        elif gas:
            assert not result['converged'] and result['eligibility'] == 'rejected'
        else:
            assert result['converged'] and result['eligibility'] == 'eligible'
        for bad in [dict(row_version=0), dict(row_version=item['row_version']+1),
                    dict(expected_sha256='0'*64), dict(expected_result_id=str(uuid4())), dict(path='x')]:
            assert 'error' in client.response(client.send(method, key | bad))
        for path in (output/'metrics.json', output/'results.h5', tmp_path/'v1'/'runs'/sid/'jobs'/jid/'history.json'):
            client.call('history.open', key)
            data = path.read_bytes()
            path.write_bytes(data+b' ' if path.name != 'history.json' else b'{}')
            assert 'error' in client.response(client.send(method, key))
            path.write_bytes(data)
            assert client.call(method, key) == result
            assert client.response(client.send('result.export_field_block', dict(job_id=jid)))['error']['data']['code'] == 'job.not_found'
        rec = tmp_path/'v1'/'runs'/sid/'jobs'/jid/'history.json'
        data = rec.read_bytes()
        for name in ('metrics_sha256', 'result_sha256'):
            altered = json.loads(data)
            altered['terminal_summary'][name] = '0'*64
            rec.write_text(json.dumps(altered), encoding='utf-8')
            assert 'error' in client.response(client.send(method, key))
        rec.write_bytes(data)
        moved = output/'missing'
        (output/'results.h5').rename(moved)
        assert client.response(client.send(method, key))['error']['data']['code'] == 'history.missing'
        moved.rename(output/'results.h5')
        assert client.call(method, key) == result
        assert not list(exchange.rglob('*.bin'))
        client.call('sys.shutdown', {})
