"""Unit tests for the standalone remote nTopCL HTTP bridge and CLI client."""
from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import sys
import threading
import time
import zipfile

import pytest

from engineering.scripts.ntop_remote import (
    BridgeRuntime,
    _BridgeHTTPServer,
    _http_request,
    _should_bypass_proxy,
    submit_remote_build,
)

_MOCK_NTOPCL = """
import json, pathlib, sys, time

args = sys.argv[1:]
if '--version' in args:
    print('nTop Automate 6.0.3-mock')
    raise SystemExit(0)

if '-t' in args:
    pathlib.Path('input_template.json').write_text(
        json.dumps({'inputs': [{'name': 'implicit_csv', 'type': 'file_path', 'value': ''}]}),
        encoding='utf-8',
    )
    pathlib.Path('output_template.json').write_text(
        json.dumps({'outputs': [{'name': 'volume_mm3', 'type': 'real', 'value': 0.0}]}),
        encoding='utf-8',
    )
    print('Loaded license successfully')
    raise SystemExit(0)

j_idx = args.index('-j')
o_idx = args.index('-o')
in_doc = json.loads(pathlib.Path(args[j_idx + 1]).read_text(encoding='utf-8'))
out_path = pathlib.Path(args[o_idx + 1])
nb_path = pathlib.Path(args[-1])
print('Loaded license successfully')

mode = in_doc.get('mock_mode', 'ok')
if mode == 'sleep':
    time.sleep(30)
    raise SystemExit(0)
if mode == 'fail':
    print('Simulated nTopCL failure', file=sys.stderr)
    raise SystemExit(2)

csv_file = pathlib.Path(in_doc['inputs'][0]['value'])
assert csv_file.is_file(), f'missing input csv: {csv_file}'
stl_file = pathlib.Path(in_doc['inputs'][1]['value'])
stl_file.parent.mkdir(parents=True, exist_ok=True)
stl_file.write_text('solid core\\nendsolid core\\n', encoding='utf-8')
if '-s' in args:
    nb_path.write_text('rebuilt-notebook-data', encoding='utf-8')
out_path.write_text(
    json.dumps({'outputs': [{'name': 'volume_mm3', 'value': 1234.5}], 'csv_bytes': csv_file.stat().st_size}),
    encoding='utf-8',
)
raise SystemExit(0)
"""


@pytest.fixture()
def bridge_fixture(tmp_path: Path):
    tpl_dir = tmp_path / 'templates'
    work_dir = tmp_path / 'work'
    tpl_dir.mkdir()
    (tpl_dir / 'tpms_implicit.ntop').write_text('original-template', encoding='utf-8')
    (tpl_dir / '路线2模板.ntop').write_text('cn-template', encoding='utf-8')
    (tpl_dir / 'ignore.txt').write_text('not-a-template', encoding='utf-8')

    mock_script = tmp_path / 'mock_ntopcl.py'
    mock_script.write_text(_MOCK_NTOPCL, encoding='utf-8')

    token = 'test-secret-token-123456'
    runtime = BridgeRuntime(
        ntopcl_exe=sys.executable,
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token=token,
        timeout_s=30,
        extra_ntop_args=['-X', 'utf8', '-B', str(mock_script)],
    )
    server = _BridgeHTTPServer(('127.0.0.1', 0), runtime)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            'url': f'http://127.0.0.1:{port}',
            'token': token,
            'tpl_dir': tpl_dir,
            'work_dir': work_dir,
        }
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
        thread.join(timeout=5)


def test_ntop_remote_uses_only_stdlib_imports():
    script = Path(__file__).resolve().parents[3] / 'engineering/scripts/ntop_remote.py'
    tree = ast.parse(script.read_text(encoding='utf-8'), filename=str(script))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split('.')[0])
    non_stdlib = roots - sys.stdlib_module_names
    assert non_stdlib == set(), f'ntop_remote.py must stay stdlib-only, found: {sorted(non_stdlib)}'


def test_bridge_auth_templates_and_schema(bridge_fixture):
    url = bridge_fixture['url']
    token = bridge_fixture['token']

    status, body = _http_request(f'{url}/health')
    assert status == 200
    health = json.loads(body)
    assert health['status'] == 'ok'
    assert health['templates_count'] == 2
    assert '6.0.3-mock' in health['ntopcl_version']

    status, _ = _http_request(f'{url}/v1/templates')
    assert status == 401
    status, _ = _http_request(f'{url}/v1/templates', token='wrong-token')
    assert status == 401

    status, body = _http_request(f'{url}/v1/templates', token=token)
    assert status == 200
    names = [row['name'] for row in json.loads(body)['templates']]
    assert names == ['tpms_implicit.ntop', '路线2模板.ntop']

    status, _ = _http_request(f'{url}/v1/templates/..%2Fevil.ntop/schema', token=token)
    assert status == 404

    status, body = _http_request(f'{url}/v1/templates/tpms_implicit.ntop/schema', token=token)
    assert status == 200
    schema = json.loads(body)
    assert schema['exit_code'] == 0
    assert schema['input_template']['inputs'][0]['name'] == 'implicit_csv'
    assert schema['output_template']['outputs'][0]['name'] == 'volume_mm3'


def test_submit_remote_build_roundtrip_and_template_immutability(bridge_fixture, tmp_path: Path):
    bundle = tmp_path / 'sample_bundle'
    bundle.mkdir()
    (bundle / 'tpms_implicit.csv').write_text('0,0,0,-0.2\n1,0,0,0.3\n', encoding='utf-8')
    out_dir = tmp_path / 'downloaded'

    inputs_payload = {
        'inputs': [
            {'name': 'implicit_csv', 'type': 'file_path', 'value': '{{INPUT_DIR}}/tpms_implicit.csv'},
            {'name': 'stl_out', 'type': 'file_path', 'value': '{{OUTPUT_DIR}}/core.stl'},
        ]
    }
    job = submit_remote_build(
        bridge_fixture['url'],
        token=bridge_fixture['token'],
        template='tpms_implicit.ntop',
        inputs_payload=inputs_payload,
        bundle_dir=bundle,
        output_dir=out_dir,
        save_notebook=True,
        poll_interval_s=0.05,
        timeout_s=20,
    )
    assert job['state'] == 'completed'
    assert job['exit_code'] == 0
    assert job['output_json']['outputs'][0]['value'] == 1234.5
    assert (out_dir / 'core.stl').read_text(encoding='utf-8').startswith('solid core')
    assert (out_dir / 'tpms_implicit.ntop').read_text(encoding='utf-8') == 'rebuilt-notebook-data'
    assert (out_dir / 'ntopcl.log').is_file()
    # Original whitelisted template must never be overwritten by -s.
    assert (bridge_fixture['tpl_dir'] / 'tpms_implicit.ntop').read_text(encoding='utf-8') == 'original-template'


def test_bridge_rejects_zip_slip_handles_failure_and_cancels_running_job(bridge_fixture, tmp_path: Path):
    url = bridge_fixture['url']
    token = bridge_fixture['token']

    # Zip Slip payload must be rejected with HTTP 400.
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, 'w') as zf:
        zf.writestr('../../escape.txt', 'bad')
        zf.writestr('_bridge_inputs.json', json.dumps({'inputs': []}))
    status, _ = _http_request(
        f'{url}/v1/jobs',
        method='POST',
        token=token,
        headers={'Content-Type': 'application/zip', 'X-TM1-Template': 'tpms_implicit.ntop'},
        data=bad_buf.getvalue(),
    )
    assert status == 400

    # Non-zero nTopCL exit returns failed state with captured log.
    fail_out = tmp_path / 'fail_out'
    failed = submit_remote_build(
        url,
        token=token,
        template='tpms_implicit.ntop',
        inputs_payload={'mock_mode': 'fail', 'inputs': []},
        output_dir=fail_out,
        poll_interval_s=0.05,
        timeout_s=20,
    )
    assert failed['state'] == 'failed'
    assert failed['exit_code'] == 2
    assert 'Simulated nTopCL failure' in failed['log_tail']
    assert (fail_out / 'ntopcl.log').is_file()

    # Running job can be cancelled via POST /v1/jobs/<id>/cancel.
    status, body = _http_request(
        f'{url}/v1/jobs',
        method='POST',
        token=token,
        headers={'Content-Type': 'application/json'},
        data=json.dumps({'template': 'tpms_implicit.ntop', 'inputs': {'mock_mode': 'sleep', 'inputs': []}}).encode('utf-8'),
    )
    assert status == 202
    job_id = json.loads(body)['job_id']
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        st, raw = _http_request(f'{url}/v1/jobs/{job_id}', token=token)
        assert st == 200
        if json.loads(raw)['state'] == 'running':
            break
        time.sleep(0.05)

    st, cancel_raw = _http_request(f'{url}/v1/jobs/{job_id}/cancel', method='POST', token=token)
    assert st == 200
    deadline = time.monotonic() + 10.0
    final = json.loads(cancel_raw)
    while final['state'] == 'running' and time.monotonic() < deadline:
        time.sleep(0.05)
        _, raw = _http_request(f'{url}/v1/jobs/{job_id}', token=token)
        final = json.loads(raw)
    assert final['state'] == 'cancelled'


def test_tailscale_and_private_urls_bypass_system_proxy():
    for url in (
        'http://100.91.218.124:8765/health',
        'http://server.tail41d2db.ts.net:8765/health',
        'http://127.0.0.1:8765/health',
        'http://192.168.1.50:8765/health',
    ):
        assert _should_bypass_proxy(url) is True
    assert _should_bypass_proxy('https://example.com/health') is False
