from dataclasses import replace
import os
from pathlib import Path

import numpy as np
import pytest

from tm1.applications.records import read_record
from tm1.applications.worker.job_store import TERMINAL
from tm1.file_io.config_io import load_config
from tm1.file_io.metrics_io import load_metrics, save_metrics
from tm1.file_io.result_io import load_result
from tm1.file_io.text_file import read_json, write_json
from tm1.run_control.module_ports import RunControl, resolve_control
from .client import HELLO, ROOT, worker

def run_args(directory, dimension=2):
    config = load_config(ROOT / f'examples/cases/air_{dimension}d.json')
    return dict(config=config.to_dict(), case_id=f'air-{dimension}d', output_dir=str(directory))

def test_file_submit_retry_conflict_and_early_cancel(tmp_path):
    store = tmp_path / 'store'
    args = run_args(tmp_path / 'run')
    params = dict(route='run.full', idempotency_key='reference', cpu_limit=2, args_file='inputs/reference.json')
    with worker(store) as client:
        client.call('protocol.hello', HELLO)
        (store / 'inputs').mkdir()
        for value in ('NaN', '1e400', '1' + '0' * 400):
            (store / params['args_file']).write_text('{"value":' + value + '}', encoding='utf-8')
            error = client.response(client.send('job.submit', params))['error']['data']
            assert error['code'] == 'protocol.invalid_arguments'
            assert error['details']['path'] == 'params.args_file' and 'finite' in error['message']
        write_json(store / params['args_file'], args)
        first = client.call('job.submit', params)
        jid = first['job_id']
        client.call('job.cancel', dict(job_id=jid))
        terminal = client.wait_state(jid, TERMINAL)
        assert terminal['state'] == 'cancelled', terminal
        assert not (tmp_path / 'run' / 'results.h5').exists()
        assert 'args' not in terminal and read_json(store / jid / 'job.json')['args'] == args
        assert client.call('job.submit', dict(params, args_file=params['args_file'])) == terminal
        for method, request, code in (
                ('job.submit', dict(params, cpu_limit=1), 'job.idempotency_conflict'),
                ('job.pause', dict(job_id=jid), 'job.action_unsupported')):
            response = client.response(client.send(method, request))
            assert response['error']['data']['code'] == code
        assert client.call('job.cancel', dict(job_id=jid)) == terminal
        query = dict(job_id=jid, after_seq=0, until_seq=terminal['last_seq'], limit=100)
        page = client.call('job.events', query)
        assert not page['has_more'] and [event['seq'] for event in page['events']] == list(range(1, terminal['last_seq'] + 1))
        assert sum(event['data'].get('state') in TERMINAL for event in page['events']) == 1
        for key in ('after_seq', 'until_seq', 'limit'):
            invalid = (True, False, 1.3, 1., -1)
            for value in invalid + ((0,) if key == 'limit' else ()):
                error = client.response(client.send('job.events', {**query, key: value}))['error']
                assert error['code'] == -32602
                assert error['data']['details']['path'] == f'params.{key}'
        for empty in (dict(query, after_seq=terminal['last_seq']), dict(query, until_seq=0)):
            last = client.call('job.events', empty)
            assert last['events'] == [] and last['has_more'] is False

@pytest.mark.parametrize('dimension', [2, 3])
def test_worker_fields_metrics_warnings_and_verdict_equal_direct(tmp_path, dimension):
    from tm1.compute import compute
    args = run_args(tmp_path / 'out', dimension)
    config = load_config(ROOT / f'examples/cases/air_{dimension}d.json')
    control = resolve_control(RunControl(cpu_threads=1, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION')))
    _, expected, metrics = compute(config, case_id=args['case_id'], control=control)
    if dimension == 3:
        args['checkpoint_interval_s'] = 30
    with worker(tmp_path / 'store', native_library=control.native_library) as client:
        client.call('protocol.hello', HELLO)
        params = dict(route='run.full', idempotency_key='one', cpu_limit=1, args=args)
        first = client.call('job.submit', params)
        actual = client.wait_state(first['job_id'], TERMINAL, timeout=120)
        assert actual['state'] == 'completed', actual
        if dimension == 3:
            record = read_json(actual['outputs']['run'])
            assert Path(record['native_source']) == Path(control.native_library).resolve()
            assert record['requested_cpu_threads'] == 1
        field_path = Path(actual['outputs']['result'])
        field = load_result(field_path)
        performance = load_metrics(actual['outputs']['metrics'])
        assert field.fields.keys() == expected.fields.keys()
        for name, array in field.fields.items():
            np.testing.assert_array_equal(array, expected.fields[name], err_msg=name)
        assert field.run_status == expected.run_status
        for key in ('warnings_list', 'envelope_warnings'):
            assert field.metadata['diagnostics'].get(key) == expected.metadata['diagnostics'].get(key)
        assert field.metadata['notices'] == expected.metadata['notices']
        assert performance.metrics == metrics.metrics
        assert performance.qualification['design'] == metrics.qualification['design']
        assert actual['summary']['converged'] == expected.run_status['converged']
        view = read_record(field_path, metrics_file=actual['outputs']['metrics'])
        assert view['body']['metrics']['Q']['value'] == metrics.metrics['Q'].value
        assert read_record(field_path)['body']['metrics']['status'] == 'not_recorded'
        other = tmp_path / 'other.json'
        save_metrics(replace(performance, source_result_id='other', qualification={}), other)
        assert 'another result' in read_record(field_path, metrics_file=other)['body']['metrics']['reason']
        again = client.call('job.submit', dict(params, idempotency_key='two'))
        failure = client.wait_state(again['job_id'], TERMINAL)
        assert failure['state'] == 'failed' and failure['error']['code'] == 'job.output_exists'
        assert failure['outputs'] == {}


def test_private_study_routes_cannot_enter_job_submit(tmp_path):
    from tm1.applications.worker.job_store import supported_actions

    route = "optimization.export_ntop"
    assert not supported_actions(route, {})
    assert not supported_actions(route, {"ntop_action": "build"})
    with worker(tmp_path / "store") as client:
        for action in ("check", "build"):
            args = dict(desktop_study=True, ntop_action=action)
            assert supported_actions(route, args) == ["cancel"]
            for bad in (args, dict(task={"kind": "ntop_" + action}), dict(ntop_private={})):
                msg = client.send("job.submit", dict(route=route, cpu_limit=1, idempotency_key="private", args=bad))
                assert "error" in client.response(msg)
    assert not list(tmp_path.rglob("job.json"))
