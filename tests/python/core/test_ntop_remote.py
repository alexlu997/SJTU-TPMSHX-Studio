"""Unit tests for the standalone remote nTopCL HTTP bridge and CLI client."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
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
    compute_port_boxes_mm,
    prepare_remote_job,
    submit_remote_build,
    verify_sealed_v2_bundle,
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
if mode == 'sleep_short':
    time.sleep(0.4)
    out_path.write_text(json.dumps({'template_content': nb_path.read_text(encoding='utf-8')}), encoding='utf-8')
    raise SystemExit(0)
if mode == 'empty_outputs':
    out_path.write_text(json.dumps({'outputs': []}), encoding='utf-8')
    raise SystemExit(0)
if mode == 'exponents':
    out_path.write_bytes(b'[' + b'1e8,' * 199999 + b'1e8]')
    (out_path.parent / 'a.txt').write_bytes(b'a')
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
            'runtime': runtime,
        }
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
        thread.join(timeout=5)


def _stored_output(fixture, raw):
    import uuid
    from engineering.scripts import ntop_remote as bridge

    job_id = '20270101T000000Z-00000001'
    job_dir = fixture['work_dir'] / f'job-{job_id}'
    outputs = job_dir / 'outputs'
    outputs.mkdir(parents=True)
    (outputs / 'a.txt').write_bytes(b'a')
    target = outputs / 'output.json'
    target.write_bytes(raw)
    rec = bridge.JobRecord(
        job_id, 'tpms_implicit.ntop', False, state='completed', exit_code=0, job_dir=job_dir,
        request_id=str(uuid.uuid4()), output_files=bridge.collect_manifest(outputs),
    )
    fixture['runtime']._persist(rec, create=True)
    return rec, target


@pytest.mark.windows_only
@pytest.mark.skipif(sys.platform != 'win32', reason='Windows sharing modes')
@pytest.mark.parametrize('tamper', [False, True])
def test_recover_output_after_exclusive_lock(bridge_fixture, tmp_path, tamper):
    import ctypes
    from engineering.scripts import ntop_remote as bridge

    raw = b'{"ok":1}'
    saved, target = _stored_output(bridge_fixture, raw)
    rt = bridge_fixture['runtime']
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                   ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(target), 0x80000000, 0, None, 3, 0, None)
    assert handle and handle != ctypes.c_void_p(-1).value
    try:
        locked = rt.lookup_request(saved.request_id)
        assert locked.output_json is None
        assert rt.get_job(saved.job_id).output_json is None
        with pytest.raises(PermissionError):
            target.unlink()
    finally:
        assert kernel.CloseHandle(handle)
    if tamper:
        target.write_bytes(b'{"ok":2}')
    dest = tmp_path / 'download.json'
    options = dict(token=bridge_fixture['token'], job_id=saved.job_id, filename='output.json', dest_path=dest)
    if tamper:
        assert rt.lookup_request(saved.request_id).output_json is None
        with pytest.raises(RuntimeError, match='output.json manifest entry lacks output_json'):
            bridge.fetch_remote_output_file(bridge_fixture['url'], **options)
        assert not dest.exists()
        url = f"{bridge_fixture['url']}/v1/jobs/{saved.job_id}/files/output.json"
        status, _ = bridge._http_request(url, token=bridge_fixture['token'])
        assert status == 404
    else:
        assert bridge.fetch_remote_output_file(bridge_fixture['url'], **options).read_bytes() == raw
        assert rt.lookup_request(saved.request_id).output_json == {'ok': 1}
    assert rt._order == [saved.job_id]


@pytest.mark.parametrize('count', [170000, 200000])
def test_status_budget_and_verified_split_output(bridge_fixture, tmp_path, count):
    from engineering.scripts import ntop_remote as bridge

    base, token = bridge_fixture['url'], bridge_fixture['token']
    raw = b'[' + b'1e8,' * (count - 1) + b'1e8]'
    saved, target = _stored_output(bridge_fixture, raw)
    for route in (f'requests/{saved.request_id}', f'jobs/{saved.job_id}'):
        status, body = bridge._http_request(f'{base}/v1/{route}', token=token)
        assert status == 200 and len(body) <= 2 << 20
        job = bridge.read_json(body)
        assert job['artifact_ready'] and job['output_files'] == saved.output_files
        if count == 200000:
            assert job['output_json'] is None
            assert job['output_json_canonical_sha256'] == bridge._canonical_json_sha256(json.loads(raw))
        else:
            assert job['output_json'] == json.loads(raw)
            assert 'output_json_canonical_sha256' not in job
    for name, expected in [('a.txt', b'a'), ('output.json', raw)]:
        path = bridge.fetch_remote_output_file(
            base, token=token, job_id=saved.job_id, filename=name, dest_path=tmp_path / name,
        )
        assert path.read_bytes() == expected
    status, archive = bridge._http_request(f'{base}/v1/jobs/{saved.job_id}/artifact', token=token)
    assert status == 200
    bridge._verify_artifact_zip_against_manifest(archive, job)
    if count == 200000:
        with pytest.raises(RuntimeError, match='disagrees'):
            bridge._verify_artifact_zip_against_manifest(archive, dict(job, output_json_canonical_sha256='0' * 64))
        target.write_bytes(raw.replace(b'1e8', b'2e8', 1))
        with pytest.raises(RuntimeError, match='manifest'):
            bridge._restore_split_output(base, job, token=token)


def test_submit_restores_split_output_before_zip_delivery(bridge_fixture, tmp_path):
    bundle = tmp_path / 'input'
    bundle.mkdir()
    job = submit_remote_build(
        bridge_fixture['url'], token=bridge_fixture['token'], template='tpms_implicit.ntop',
        inputs_payload={'inputs': [], 'mock_mode': 'exponents'}, bundle_dir=bundle, output_dir=tmp_path / 'out',
        save_notebook=False, poll_interval_s=0.05, timeout_s=20,
    )
    assert job['output_json'] == [1e8] * 200000
    assert (tmp_path / 'out' / 'a.txt').read_bytes() == b'a'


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


def test_bridge_auth_templates_schema_and_same_mtime_rehash(bridge_fixture):
    url = bridge_fixture['url']
    token = bridge_fixture['token']
    tpl_path = bridge_fixture['tpl_dir'] / 'tpms_implicit.ntop'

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
    tpl_rows = json.loads(body)['templates']
    assert [row['name'] for row in tpl_rows] == ['tpms_implicit.ntop', '路线2模板.ntop']
    orig_sha = hashlib.sha256(b'original-template').hexdigest()
    assert tpl_rows[0]['sha256'] == orig_sha

    # A09: Same-size + preserved-mtime overwrite must be detected immediately (no stale mtime hash cache).
    st_before = tpl_path.stat()
    tpl_path.write_bytes(b'MUTATED!-template')
    os.utime(tpl_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    mutated_sha = hashlib.sha256(b'MUTATED!-template').hexdigest()
    assert mutated_sha != orig_sha
    status, body = _http_request(f'{url}/v1/templates', token=token)
    assert json.loads(body)['templates'][0]['sha256'] == mutated_sha
    status, body = _http_request(f'{url}/v1/templates/tpms_implicit.ntop/schema', token=token)
    assert status == 200
    schema = json.loads(body)
    assert schema['exit_code'] == 0
    assert schema['template_sha256'] == mutated_sha
    assert schema['input_template']['inputs'][0]['name'] == 'implicit_csv'

    status, _ = _http_request(f'{url}/v1/templates/..%2Fevil.ntop/schema', token=token)
    assert status == 404


def test_submit_remote_build_roundtrip_template_binding_and_immutability(bridge_fixture, tmp_path: Path):
    bundle = tmp_path / 'sample_bundle'
    bundle.mkdir()
    (bundle / 'tpms_implicit.csv').write_text('0,0,0,-0.2\n1,0,0,0.3\n', encoding='utf-8')
    out_dir = tmp_path / 'downloaded'
    expected_sha = hashlib.sha256(b'original-template').hexdigest()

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
        expected_template_sha256=expected_sha,
        required_outputs=['core.stl'],
        require_output_json=True,
    )
    assert job['state'] == 'completed'
    assert job['exit_code'] == 0
    assert job['template_sha256'] == expected_sha
    assert job['output_json']['outputs'][0]['value'] == 1234.5
    out_names = {row['name']: row for row in job['output_files']}
    assert {'core.stl', 'ntopcl.log', 'output.json', 'tpms_implicit.ntop'} <= set(out_names)
    assert out_names['core.stl']['sha256'] == hashlib.sha256((out_dir / 'core.stl').read_bytes()).hexdigest()
    assert (out_dir / 'tpms_implicit.ntop').read_text(encoding='utf-8') == 'rebuilt-notebook-data'
    assert (bridge_fixture['tpl_dir'] / 'tpms_implicit.ntop').read_text(encoding='utf-8') == 'original-template'

    # A09: Mismatched expected_template_sha256 must be rejected at submit time.
    with pytest.raises(RuntimeError, match='HTTP 400|does not match expected'):
        submit_remote_build(
            bridge_fixture['url'],
            token=bridge_fixture['token'],
            template='tpms_implicit.ntop',
            inputs_payload=inputs_payload,
            bundle_dir=bundle,
            expected_template_sha256='0' * 64,
            poll_interval_s=0.05,
            timeout_s=20,
        )

    # A09: Missing required output on completed job must fail verification.
    with pytest.raises(RuntimeError, match='missing non-empty required output'):
        submit_remote_build(
            bridge_fixture['url'],
            token=bridge_fixture['token'],
            template='tpms_implicit.ntop',
            inputs_payload={'mock_mode': 'empty_outputs', 'inputs': []},
            expected_template_sha256=expected_sha,
            required_outputs=['FinalBody.stl'],
            poll_interval_s=0.05,
            timeout_s=20,
        )

    # A09: Replacing template on disk AFTER submission does not alter the queued snapshot executed by nTopCL.
    st, raw = _http_request(
        f'{bridge_fixture["url"]}/v1/jobs',
        method='POST',
        token=bridge_fixture['token'],
        headers={'Content-Type': 'application/json'},
        data=json.dumps({
            'template': 'tpms_implicit.ntop',
            'expected_template_sha256': expected_sha,
            'inputs': {'mock_mode': 'sleep_short', 'inputs': []},
        }).encode('utf-8'),
    )
    assert st == 202
    job_id = json.loads(raw)['job_id']
    (bridge_fixture['tpl_dir'] / 'tpms_implicit.ntop').write_text('replaced-while-running', encoding='utf-8')
    deadline = time.monotonic() + 10.0
    final = json.loads(raw)
    while final['state'] in ('queued', 'running') and time.monotonic() < deadline:
        time.sleep(0.05)
        _, body = _http_request(f'{bridge_fixture["url"]}/v1/jobs/{job_id}', token=bridge_fixture['token'])
        final = json.loads(body)
    assert final['state'] == 'completed'
    assert final['template_sha256'] == expected_sha
    assert final['output_json']['template_content'] == 'original-template'


@pytest.mark.parametrize('mode', ['default', 'required', 'download'])
@pytest.mark.parametrize('fault', ['duplicate', 'name', 'bytes', 'sha256'])
def test_submit_rejects_invalid_output_files_before_download(tmp_path, monkeypatch, mode, fault):
    from engineering.scripts import ntop_remote as bridge

    item = dict(name='a.txt', bytes=1, sha256=hashlib.sha256(b'a').hexdigest())
    files = [item, item] if fault == 'duplicate' else [{k: v for k, v in item.items() if k != fault}]
    job = dict(job_id='test', state='completed', exit_code=0, template='test.ntop',
               output_json=None, output_files=files, artifact_ready=True)

    def submit(url, **kwargs):
        assert url.endswith('/v1/jobs') and kwargs['method'] == 'POST'
        return 202, json.dumps(job).encode()

    monkeypatch.setattr(bridge, '_http_request', submit)
    options = {'default': {}, 'required': dict(required_outputs=('a.txt',)), 'download': dict(output_dir=tmp_path)}
    with pytest.raises(RuntimeError, match='Duplicate output_files' if fault == 'duplicate' else 'Invalid output_files'):
        submit_remote_build('http://127.0.0.1:1', token='test', template='test.ntop',
                            inputs_payload={}, **options[mode])
    assert not list(tmp_path.iterdir())


def _output_entry(value):
    raw = json.dumps(value).encode('utf-8')
    return dict(name='output.json', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize('module', ['tm1.applications.ntop.bridge', 'engineering.scripts.ntop_remote'])
@pytest.mark.parametrize('raw, inline, error', [
    (b'{}', {'wrong': True}, 'disagrees with inline'),
    (b'{}', {}, None),
    (b'{\n  "b": 2, "a": 1\n}', {'a': 1, 'b': 2}, None),
    (b'[1.0, 2e0, 3]', [1, 2, 3.0], None),
    (b'{"v":[true]}', {'v': [1]}, 'disagrees with inline'),
    (b'{"v":[0]}', {'v': [False]}, 'disagrees with inline'),
    (b'[1]', [], 'disagrees with inline'),
    (b'[1, 2]', [2, 1], 'disagrees with inline'),
    (b'{"v":1e999}', {'v': 1}, 'Non-finite JSON value'),
])
def test_default_submit_cli_verifies_inline_output(tmp_path, monkeypatch, module, raw, inline, error):
    from importlib import import_module

    bridge = import_module(module)
    base = 'http://127.0.0.1:1'
    job_id = '20270102T000000Z-abcdef01'
    entry = dict(name='output.json', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    job = dict(job_id=job_id, state='completed', exit_code=0, template='t.ntop',
               artifact_ready=True, output_files=[entry], output_json=inline)
    requests = []

    def request(url, *, method='GET', token, **kwargs):
        assert token == 'tok123456'
        requests.append((method, url))
        if method == 'POST':
            return 202, json.dumps(job).encode()
        assert kwargs['limit'] == len(raw)
        return 200, raw

    monkeypatch.setattr(bridge, '_http_request', request)
    inputs = tmp_path / 'inputs.json'
    inputs.write_text('{}', encoding='utf-8')
    args = ['submit', '--server', base, '--token', 'tok123456', '--inputs', str(inputs), '--template', 't.ntop']
    if error is None:
        assert bridge.main(args) == 0
    else:
        with pytest.raises((RuntimeError, ValueError), match=error):
            bridge.main(args)
    assert requests == [('POST', f'{base}/v1/jobs'), ('GET', f'{base}/v1/jobs/{job_id}/files/output.json')]


@pytest.mark.parametrize('status, data, size', [(404, b'{}', 2), (200, b'{}', 3), (200, b'{ ', 2)])
def test_default_submit_checks_output_file_before_parsing(monkeypatch, status, data, size):
    from engineering.scripts import ntop_remote as bridge

    job = dict(job_id='20270102T000000Z-abcdef01', state='completed', exit_code=0, template='t.ntop',
               artifact_ready=True, output_files=[dict(_output_entry({}), bytes=size)], output_json={})

    def request(url, *, method='GET', **kwargs):
        if method == 'POST':
            return 202, json.dumps(job).encode()
        assert url.endswith('/files/output.json') and kwargs['limit'] == size
        return status, data

    monkeypatch.setattr(bridge, '_http_request', request)
    with pytest.raises(RuntimeError, match='output.json.*manifest'):
        submit_remote_build('http://127.0.0.1:1', token='tok123456', template='t.ntop', inputs_payload={})


@pytest.mark.parametrize('module', ['tm1.applications.ntop.bridge', 'engineering.scripts.ntop_remote'])
@pytest.mark.parametrize('download', [False, True])
def test_submit_cli_checks_delivery_before_download(tmp_path, monkeypatch, module, download):
    from importlib import import_module

    bridge = import_module(module)
    inputs, output = tmp_path / 'inputs.json', tmp_path / 'out'
    inputs.write_text('{}', encoding='utf-8')
    args = ['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456',
            '--inputs', str(inputs), '--template', 't.ntop']
    if download:
        args.extend(['--out-dir', str(output)])
    item = dict(name='part.txt', bytes=1, sha256=hashlib.sha256(b'x').hexdigest())
    valid = dict(artifact_ready=True, output_files=[item])
    requests = []

    def request(url, *, method='GET', **kwargs):
        requests.append((method, url.rsplit('/', 1)[-1]))
        if method == 'POST':
            return 202, json.dumps(dict(job_id='r1', state='completed', exit_code=0,
                                        template='t.ntop', **response)).encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('part.txt', b'x')
        return 200, buf.getvalue()

    monkeypatch.setattr(bridge, '_http_request', request)
    invalid = [
        dict(artifact_ready=True), dict(valid, output_files=[]),
        dict(valid, output_files=[item, item]), dict(valid, output_files=[item, dict(item, name='PART.TXT')]),
        dict(valid, artifact_ready=False), dict(valid, artifact_ready='false'), dict(artifact_ready=1),
        dict(valid, output_json={}), dict(output_json={}), dict(valid, output_files=[_output_entry({})]),
        dict(valid, output_json={}, output_files=[dict(_output_entry({}), bytes=0)]),
    ]
    if download:
        invalid.extend([{}, dict(artifact_ready=False), dict(output_files=[item])])
    for response in invalid:
        requests.clear()
        with pytest.raises(RuntimeError, match='artifact_ready|output_files|output.json'):
            bridge.main(args)
        assert requests == [('POST', 'jobs')]
        assert not output.exists()
    response = dict(valid, output_json={'v': float('nan')}, output_files=[_output_entry({'v': 1})])
    requests.clear()
    with pytest.raises(ValueError, match='Non-finite JSON value'):
        bridge.main(args)
    assert requests == [('POST', 'jobs')]
    response = valid
    requests.clear()
    assert bridge.main(args) == 0
    assert requests == [('POST', 'jobs')] + ([('GET', 'artifact')] if download else [])
    if download:
        assert (output / 'part.txt').read_bytes() == b'x'
    else:
        assert not output.exists()


def test_default_submit_checks_diagnostics_and_allows_no_files(monkeypatch):
    from engineering.scripts import ntop_remote as bridge

    job = dict(job_id='test', template='test.ntop', state='completed', exit_code=0)

    def submit(url, **kwargs):
        assert url.endswith('/v1/jobs') and kwargs['method'] == 'POST'
        return 202, json.dumps(job).encode()

    monkeypatch.setattr(bridge, '_http_request', submit)
    args = dict(server_url='http://127.0.0.1:1', token='test', template='test.ntop', inputs_payload={})
    assert submit_remote_build(**args) == job
    job.update(state='failed', exit_code=1, output_files=[])
    assert submit_remote_build(**args) == job
    log = dict(name='ntopcl.log', bytes=1, sha256=hashlib.sha256(b'a').hexdigest())
    job.update(output_files=[log, log])
    with pytest.raises(RuntimeError, match='Duplicate output_files'):
        submit_remote_build(**args)


def test_submit_without_download_skips_zip_and_serves_artifact_on_demand(bridge_fixture, tmp_path: Path):
    bundle = tmp_path / 'sample_bundle'
    bundle.mkdir()
    (bundle / 'tpms_implicit.csv').write_text('0,0,0,-0.2\n1,0,0,0.3\n', encoding='utf-8')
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
        output_dir=None,
        poll_interval_s=0.05,
        timeout_s=20,
    )
    assert job['state'] == 'completed'
    assert job['artifact_bytes'] == 0
    assert job['artifact_ready'] is True
    job_dir = bridge_fixture['work_dir'] / f'job-{job["job_id"]}'
    assert not (job_dir / 'artifact.zip').exists()
    assert 'core.stl' in {row['name'] for row in job['output_files']}

    st, zip_bytes = _http_request(
        f'{bridge_fixture["url"]}/v1/jobs/{job["job_id"]}/artifact',
        token=bridge_fixture['token'],
    )
    assert st == 200
    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
        assert 'core.stl' in zf.namelist()


def test_bridge_rejects_zip_slip_handles_failure_and_cancels_running_job(bridge_fixture, tmp_path: Path):
    url = bridge_fixture['url']
    token = bridge_fixture['token']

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


def _make_ports_crossflow(domain_mm: list[float]) -> list[dict]:
    dx, dy, dz = domain_mm
    return [
        {
            'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0],
            'center_mm': [0.0, 0.5 * dy, 0.5 * dz],
            'ranges_mm': [[0.0, 0.0], [0.0, dy], [0.0, dz]], 'full_face': True,
        },
        {
            'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0],
            'center_mm': [dx, 0.5 * dy, 0.5 * dz],
            'ranges_mm': [[dx, dx], [0.0, dy], [0.0, dz]], 'full_face': True,
        },
        {
            'side': 'B', 'role': 'inlet', 'face': 'y_min', 'flow': [0, 1, 0],
            'center_mm': [0.5 * dx, 0.0, 0.5 * dz],
            'ranges_mm': [[0.0, dx], [0.0, 0.0], [0.0, dz]], 'full_face': True,
        },
        {
            'side': 'B', 'role': 'outlet', 'face': 'y_max', 'flow': [0, 1, 0],
            'center_mm': [0.5 * dx, dy, 0.5 * dz],
            'ranges_mm': [[0.0, dx], [dy, dy], [0.0, dz]], 'full_face': True,
        },
    ]


def _grid_csv_bytes(dom: list[float], counts: list[int], cols: int, val_fn) -> bytes:
    nx, ny, nz = counts
    hx, hy, hz = dom[0] / (nx - 1), dom[1] / (ny - 1), dom[2] / (nz - 1)
    lines = []
    for iz in range(nz):
        for iy in range(ny):
            for ix in range(nx):
                x, y, z = ix * hx, iy * hy, iz * hz
                extra = val_fn(x, y, z)
                vals = [x, y, z, *extra]
                assert len(vals) == cols
                lines.append(','.join(f'{v:.17g}' for v in vals))
    return ('\n'.join(lines) + '\n').encode('ascii')


def _seal_bundle_docs(dest: Path, base_names: list[str], mapping_base: dict, prov_base: dict) -> Path:
    records = [
        {
            'name': name,
            'bytes': (dest / name).stat().st_size,
            'sha256': hashlib.sha256((dest / name).read_bytes()).hexdigest(),
        }
        for name in base_names
    ]
    m_base = dict(mapping_base)
    if 'content_sha256' in m_base and m_base['content_sha256'] == '__AUTO__':
        m_base['content_sha256'] = hashlib.sha256(
            json.dumps(records, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True).encode('utf-8')
        ).hexdigest()
    p_base = dict(prov_base)
    if m_base.get('plan_sha256') == '__AUTO__':
        m_clean = {k: v for k, v in m_base.items() if k != 'plan_sha256'}
        p_clean = {k: v for k, v in p_base.items() if k != 'plan_sha256'}
        plan_sha = hashlib.sha256(
            json.dumps([m_clean, p_clean], ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True).encode('utf-8')
        ).hexdigest()
        m_base['plan_sha256'] = plan_sha
        p_base['plan_sha256'] = plan_sha
    mapping = {**m_base, 'files': records}
    mapping_bytes = (json.dumps(mapping, indent=2) + '\n').encode('utf-8')
    (dest / 'ntop_mapping.json').write_bytes(mapping_bytes)
    map_rec = {'name': 'ntop_mapping.json', 'bytes': len(mapping_bytes), 'sha256': hashlib.sha256(mapping_bytes).hexdigest()}
    prov = {
        **p_base,
        'created_utc': '2026-12-28T00:00:00.000000Z',
        'files': [*records, map_rec],
    }
    (dest / 'provenance.json').write_bytes((json.dumps(prov, indent=2) + '\n').encode('utf-8'))
    return dest


def _write_sealed_bundle(
    dest: Path,
    *,
    topology: str = 'Gyroid',
    domain_mm: list[float] | None = None,
    ports: list[dict] | None = None,
    with_implicit: bool = False,
    implicit_eligible: bool = True,
    implicit_requested_override: bool | None = None,
    implicit_qc_state: str = 'pass',
    coverage: str = 'full_voxel',
    qc_state: str = 'pass',
    qc_failures: list[str] | None = None,
    qc_unresolved: list[str] | None = None,
    export_allowed: bool = True,
    mutate_mapping=None,
    mutate_prov=None,
    mutate_file=None,
) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    dom = domain_mm or [48.0, 24.0, 24.0]
    counts = [2, 2, 2]
    port_rows = ports if ports is not None else _make_ports_crossflow(dom)
    base_names = [
        'Lfield.csv', 'tfield.csv', 'geometry.csv', 'controls.csv', 'ports.csv',
        'phase_x.csv', 'phase_y.csv', 'phase_z.csv',
        'grad_phase_x.csv', 'grad_phase_y.csv', 'grad_phase_z.csv',
        'ntop_formula_zh.md',
    ]
    if with_implicit:
        base_names.append('tpms_implicit.csv')

    (dest / 'Lfield.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [7.0]))
    (dest / 'tfield.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [0.45]))
    (dest / 'geometry.csv').write_bytes(b'x_mm,y_mm,z_mm,L_mm,t_mm\n0,0,0,7,0.45\n')
    (dest / 'controls.csv').write_bytes(b'x_mm,y_mm,z_mm,L_mm,t_mm\n0,0,0,7,0.45\n')
    (dest / 'phase_x.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [0.9 * x]))
    (dest / 'phase_y.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [0.9 * y]))
    (dest / 'phase_z.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [0.9 * z]))
    (dest / 'grad_phase_x.csv').write_bytes(_grid_csv_bytes(dom, counts, 6, lambda x, y, z: [0.9, 0.0, 0.0]))
    (dest / 'grad_phase_y.csv').write_bytes(_grid_csv_bytes(dom, counts, 6, lambda x, y, z: [0.0, 0.9, 0.0]))
    (dest / 'grad_phase_z.csv').write_bytes(_grid_csv_bytes(dom, counts, 6, lambda x, y, z: [0.0, 0.0, 0.9]))
    (dest / 'ntop_formula_zh.md').write_bytes(b'# formula\n')
    if with_implicit:
        (dest / 'tpms_implicit.csv').write_bytes(_grid_csv_bytes(dom, counts, 4, lambda x, y, z: [-0.2]))

    p_lines = [
        'side,role,face,flow_x,flow_y,flow_z,center_x_mm,center_y_mm,center_z_mm,'
        'x_min_mm,x_max_mm,y_min_mm,y_max_mm,z_min_mm,z_max_mm,full_face'
    ]
    for p in port_rows:
        vals = [
            *p['flow'], *p['center_mm'],
            *(x for pair in p['ranges_mm'] for x in pair),
            int(p['full_face']),
        ]
        p_lines.append(','.join([p['side'], p['role'], p['face'], *(f'{x:.17g}' for x in vals)]))
    (dest / 'ports.csv').write_bytes(('\n'.join(p_lines) + '\n').encode('utf-8'))

    if mutate_file is not None:
        mutate_file(dest)

    ordered = [*base_names, 'ntop_mapping.json', 'provenance.json']
    units = {
        'Lfield.csv': 'mm', 'tfield.csv': 'mm', 'geometry.csv': 'mm', 'controls.csv': 'mm', 'ports.csv': 'mm',
        'phase_x.csv': 'rad', 'phase_y.csv': 'rad', 'phase_z.csv': 'rad',
        'grad_phase_x.csv': 'rad/mm', 'grad_phase_y.csv': 'rad/mm', 'grad_phase_z.csv': 'rad/mm',
    }
    if with_implicit:
        units['tpms_implicit.csv'] = 'mm'

    phase_sha = 'a' * 64
    req_counts = [412, 206, 206]
    samp_counts = req_counts if coverage == 'full_voxel' else [64, 32, 32]
    total_samp = samp_counts[0] * samp_counts[1] * samp_counts[2]
    va = total_samp // 3
    vb = total_samp // 3
    vs = total_samp - va - vb

    axis_idx = {'x': 0, 'y': 1, 'z': 2}
    qc_port_rows = []
    pa_a = [0.0, 0.0, 0.0, 0.0]
    pa_b = [0.0, 0.0, 0.0, 0.0]
    pa_s = [0.0, 0.0, 0.0, 0.0]
    for pi, p in enumerate(port_rows):
        ax = axis_idx[p['face'][0]]
        tang = [d for d in range(3) if d != ax]
        win_a = (p['ranges_mm'][tang[0]][1] - p['ranges_mm'][tang[0]][0]) * (p['ranges_mm'][tang[1]][1] - p['ranges_mm'][tang[1]][0])
        own_a = 0.4 * win_a
        opp_a = 0.4 * win_a
        sol_a = win_a - own_a - opp_a
        qc_port_rows.append({
            'side': p['side'],
            'role': p['role'],
            'face': p['face'],
            'own_mm2': own_a,
            'connected_mm2': own_a,
            'opposite_mm2': opp_a,
            'solid_mm2': sol_a,
        })
        if p['side'] == 'A':
            pa_a[pi], pa_b[pi], pa_s[pi] = own_a, opp_a, sol_a
        else:
            pa_b[pi], pa_a[pi], pa_s[pi] = own_a, opp_a, sol_a

    def _comp_block(v_a: int, v_b: int, v_s: int) -> dict:
        return {
            'A': {'count': 1, 'voxels': v_a, 'internal': 0, 'mixed_roots': 0, 'main': {'voxels': v_a, 'touches_box': True, 'seed_mask': 1, 'port_area_mm2': list(pa_a), 'port_mask': 15}, 'fragments': []},
            'B': {'count': 1, 'voxels': v_b, 'internal': 0, 'mixed_roots': 0, 'main': {'voxels': v_b, 'touches_box': True, 'seed_mask': 2, 'port_area_mm2': list(pa_b), 'port_mask': 15}, 'fragments': []},
            'S': {'count': 1, 'voxels': v_s, 'internal': 0, 'mixed_roots': 0, 'main': {'voxels': v_s, 'touches_box': True, 'seed_mask': 4, 'port_area_mm2': list(pa_s), 'port_mask': 15}, 'fragments': []},
            'void': {'count': 2, 'voxels': v_a + v_b, 'internal': 0, 'mixed_roots': 0, 'main': {'voxels': v_a, 'touches_box': True, 'seed_mask': 1, 'port_area_mm2': [0.0, 0.0, 0.0, 0.0], 'port_mask': 0}, 'fragments': [{'voxels': v_b, 'touches_box': True, 'seed_mask': 2}]},
        }

    mapping_base = {
        'format': 'tm1.ntop-reverse-mapping/2',
        'coordinate_units': 'mm',
        'domain_mm': dom,
        'counts': counts,
        'ports': port_rows,
        'fields': {'L': {'min_mm': 7.0, 'max_mm': 7.0}, 't': {'min_mm': 0.45, 'max_mm': 0.45}},
        'field_units_by_file': units,
        'tpms': {'topology': topology, 'delta_levelset': 0.0},
        'phase': {'phase_plan_sha256': phase_sha, 'jacobian_rows': ['x', 'y', 'z'], 'phase_units': 'rad', 'gradient_units': 'rad/mm'},
        'wall': {'delta': 0.0, 'epsG': 1e-8, 'Gmax': 3.2, 'R_mm': 0.9},
        'qc': {
            'export_allowed': export_allowed,
            'coverage': coverage,
            'state': qc_state,
            'core': qc_state,
            'boundary': 'pass',
            'failures': list(qc_failures or []),
            'unresolved': list(qc_unresolved or []),
            'refinement_voxels': 0,
            'checked_counts': list(samp_counts),
            'wall': {'state': 'pass', 'certified': True, 'unresolved_count': 0},
            'sampling': {
                'coverage': coverage,
                'counts': list(samp_counts),
                'voxels': total_samp,
                'required_counts': list(req_counts),
                'required_voxels': req_counts[0] * req_counts[1] * req_counts[2],
                'resolution_mm': [dom[d] / samp_counts[d] for d in range(3)],
            },
            'components': {
                '6': _comp_block(va, vb, vs),
                '26': _comp_block(va, vb, vs),
            },
            'ports': qc_port_rows,
        },
        'implicit': {
            'requested': with_implicit if implicit_requested_override is None else implicit_requested_override,
            'eligible': with_implicit and implicit_eligible,
            'requested_counts': counts if with_implicit else None,
            'qc': {'state': implicit_qc_state if with_implicit else 'not_checked'},
        },
        'formula': {
            'topology': topology,
            'domain_mm': dom,
            'delta': 0.0,
            'epsG': 1e-8,
            'Gmax': 3.2,
            'R': 0.9,
            't_min': 0.45,
            'probes': [{'xyz_mm': [1.0, 2.0, 3.0], 'P': [0.0, 0.0, 0.0], 'J': [[1, 0, 0], [0, 1, 0], [0, 0, 1]], 'T': 0.45, 'F': -0.2}],
        },
        'ordered_names': ordered,
        'content_sha256': '__AUTO__',
        'plan_sha256': '__AUTO__',
    }
    prov_base = {
        'format': 'tm1.ntop-provenance/2',
        'mapping': 'ntop_mapping.json',
        'phase_plan_sha256': phase_sha,
        'plan_sha256': '__AUTO__',
    }
    if mutate_mapping is not None:
        mutate_mapping(mapping_base)
    if mutate_prov is not None:
        mutate_prov(prov_base)
    return _seal_bundle_docs(dest, base_names, mapping_base, prov_base)


def _phase_ntop_schema(mod):
    inputs = []
    for name in sorted(mod._EXACT_INPUTS_BY_STAGE['phase_ntop']):
        if name in mod._FILE_PATH_KEYS:
            inputs.append(dict(name=name, type='file_path', value=''))
        elif name in mod._LENGTH_SCALAR_KEYS:
            inputs.append(dict(name=name, type='real', units='mm', value=1.))
        elif name in mod._POINT_KEYS:
            inputs.append(dict(name=name, type='point', units='mm', value=[0., 0., 0.]))
        else:
            inputs.append(dict(name=name, type='real', value=0.))
    return dict(exit_code=0, template='tpms_phase_gyroid_ntop.ntop', template_sha256='c' * 64,
                input_template=dict(title='phase_ntop', inputs=inputs))


def assert_research_bundle_offline(folder, tmp_path, monkeypatch):
    """Replay an original bundle and a receipt made before the remote gate existed."""
    import shutil

    from engineering.scripts import ntop_remote
    from tm1.applications.ntop import bridge

    calls = []

    def forbid(url, **options):
        calls.append((url, options.get('method')))
        pytest.fail('Unexpected HTTP request')

    anchor = hashlib.sha256((folder / 'provenance.json').read_bytes()).hexdigest()
    server = 'http://127.0.0.1:1'
    submit = ['submit', '--server', server, '--token', 'tok123456']
    for module in (bridge, ntop_remote):
        verified = module.verify_sealed_v2_bundle(folder, expected_provenance_sha256=anchor)
        assert len(verified['ordered_names']) == 14
        assert all(verified[key]['watermark'] == 'research_unqualified' for key in ('mapping', 'provenance'))
        run = tmp_path / module.__name__
        options = dict(bundle_dir=folder, stage='phase_ntop', run_dir=run, expected_provenance_sha256=anchor)
        with monkeypatch.context() as mp:
            mp.setattr(module, '_http_request', forbid)
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.prepare_remote_job(**options, server_url=server, token='tok123456')
            assert not run.exists()
            with mp.context() as old:
                old.setattr(module, '_assert_remote_delivery_eligible', lambda verified: None)
                receipt = module.prepare_remote_job(**options, schema_doc=_phase_ntop_schema(module))
                module.verify_preparation(receipt)
                old_zip = io.BytesIO()
                module.pack_verified_upload(
                    old_zip, Path(receipt['upload_dir']), receipt['upload_manifest'],
                    json.loads(Path(receipt['inputs_json']).read_text(encoding='utf-8')),
                )
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.verify_preparation(receipt)
            with pytest.raises(SystemExit, match='Remote delivery denied'):
                module.main([*submit, '--receipt', str(run / 'build_receipt.json')])
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.main([*submit, '--template', receipt['template'], '--inputs', receipt['inputs_json'],
                             '--bundle-dir', str(folder)])
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.submit_remote_build(server, token='tok123456', template=receipt['template'], inputs_payload={},
                                           bundle_dir=Path(receipt['upload_dir']), upload_manifest=receipt['upload_manifest'])
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.remote_submit(
                    server, template=receipt['template'], template_sha256=receipt['template_sha256'],
                    request_id='12345678-1234-4123-8123-123456789abc', stage='phase_ntop',
                    archive=old_zip, token='tok123456',
                )
            stripped_zip = io.BytesIO()
            with zipfile.ZipFile(stripped_zip, 'w') as zf:
                zf.writestr('_bridge_inputs.json', b'{}\n')
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.remote_submit(
                    server, template=receipt['template'], template_sha256=receipt['template_sha256'],
                    request_id='12345678-1234-4123-8123-123456789abc', stage='phase_ntop',
                    archive=stripped_zip, token='tok123456',
                )
            degraded = tmp_path / (module.__name__ + '_degraded')
            shutil.copytree(Path(receipt['upload_dir']), degraded)
            for name in ('ntop_mapping.json', 'provenance.json'):
                doc = json.loads((degraded / name).read_text(encoding='utf-8'))
                for key in ('source_format', 'certification', 'watermark', 'disclaimer_zh', 'states', 'design'):
                    doc.pop(key, None)
                (degraded / name).write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
            with pytest.raises(ValueError, match='Remote delivery denied'):
                module.main([*submit, '--template', receipt['template'], '--inputs', receipt['inputs_json'],
                             '--bundle-dir', str(degraded)])
            missing_both = tmp_path / (module.__name__ + '_missing_both')
            shutil.copytree(Path(receipt['upload_dir']), missing_both)
            for name in ('ntop_mapping.json', 'provenance.json'):
                (missing_both / name).unlink()
            inputs_doc = json.loads(Path(receipt['inputs_json']).read_text(encoding='utf-8'))
            with pytest.raises(ValueError, match='Remote delivery denied: missing bundle metadata'):
                module.main([*submit, '--template', receipt['template'], '--inputs', receipt['inputs_json'],
                             '--bundle-dir', str(missing_both)])
            with pytest.raises(ValueError, match='Remote delivery denied: missing bundle metadata'):
                module.submit_remote_build(
                    server, token='tok123456', template=receipt['template'],
                    inputs_payload=inputs_doc, bundle_dir=missing_both,
                )
            same_bytes = module._pack_bundle_with_inputs(missing_both, inputs_doc)
            with pytest.raises(ValueError, match='Remote delivery denied: missing bundle metadata'):
                module.remote_submit(
                    server, template=receipt['template'], template_sha256=receipt['template_sha256'],
                    request_id='12345678-1234-4123-8123-123456789abc', stage='phase_ntop',
                    archive=io.BytesIO(same_bytes), token='tok123456',
                )
            assert calls == []


def test_real_hx_research_bundle_stays_offline(tmp_path, monkeypatch):
    from uuid import uuid4

    from tests.python.worker.test_adjoint_study import _pick, task
    from tests.python.worker.test_p2c_history_store import desktop_worker
    from tests.python.worker.test_study import submit, view, wait

    sid = f'{uuid4()}-1'
    with desktop_worker(tmp_path, sid, hx=True) as (client, _):
        done = wait(client, submit(client, task(qc='after_solve')))
        source = dict(kind='candidate', pick=_pick(client, view(client, done)))
        sample = dict(route='phase_v2', counts=[11, 7, 5], sampling='boundaries')
        preview = wait(client, submit(client, dict(kind='preview', source=source, sample=sample)))['result']['value']
        assert preview['states']['handoff'] == 'research_only' and preview['design']['eligible'] is False
        export = dict(kind='export', route='phase_v2', preview_token=preview['preview_token'],
                      plan_sha256=preview['plan_sha256'], research_handoff=True,
                      research_acknowledgment_sha256=preview['research_acknowledgment_sha256'])
        if preview['warning_sha256']:
            export['confirmed_warning_sha256'] = preview['warning_sha256']
        staged = wait(client, submit(client, export), 'publishing')
        folder = tmp_path / 'v1/tmp' / sid / staged['job']['request_id'] / 'out'
        assert_research_bundle_offline(folder, tmp_path, monkeypatch)
        ack = dict(v=1, job=staged['job'], outcome='published', plan_sha256=export['plan_sha256'],
                   provenance_sha256=staged['staged']['files'][-1]['sha256'])
        assert client.call('study.publish_ack', dict(request=ack))['settled']


def test_adjoint_remote_requires_two_identical_positive_certificates(tmp_path, monkeypatch):
    from copy import deepcopy
    from engineering.scripts import ntop_remote
    from tm1.applications.ntop import bridge

    states = dict(recompute='passed', comparison='improved', physical='passed', design='eligible',
                  handoff='ready', qc='pass')
    design = dict(status='eligible', eligible=True, reasons=[])
    roles = dict(baseline=design, candidate=design)
    cert = dict(calibration_verified=True, states=states, design=design, design_by_role=roles,
                watermark=None, handoff_if_qc_passes='ready')
    terms = dict(source_format='optimization_adjoint_v1', certification=cert, watermark=None,
                 states=states, design=design, design_by_role=roles)

    def qualify(doc):
        doc.update(terms)

    bundle = _write_sealed_bundle(tmp_path / 'positive', mutate_mapping=qualify, mutate_prov=qualify)
    for mod in (bridge, ntop_remote):
        checked = mod.verify_sealed_v2_bundle(bundle)
        for key in ('mapping', 'provenance'):
            for field in terms:
                broken = deepcopy(checked)
                broken[key].pop(field)
                with pytest.raises(ValueError, match='Remote delivery denied'):
                    mod._assert_remote_delivery_eligible(broken)
            for field, value in (('watermark', 'draft'), ('research_handoff', True), ('disclaimer_zh', ''),
                                 ('states', dict(states, handoff='research_only')), ('design', dict(design, eligible=False))):
                broken = deepcopy(checked)
                broken[key][field] = value
                with pytest.raises(ValueError, match='Remote delivery denied'):
                    mod._assert_remote_delivery_eligible(broken)
        for change in (dict(calibration_verified=1), dict(comparison={'status': 'no_gain'}),
                       dict(physical={'candidate': {'passed': False}}), dict(calibration={'baseline': {}}),
                       dict(design_by_role={'candidate': design}),
                       dict(design_by_role=dict(roles, baseline=dict(design, reasons=['rejected']))),
                       dict(states=dict(states, comparison='no_gain')), dict(states=dict(states, physical='failed')),
                       dict(states=dict(states, recompute='pending'))):
            broken = deepcopy(checked)
            for key in ('mapping', 'provenance'):
                broken[key]['certification'].update(change)
                broken[key]['states'] = broken[key]['certification']['states']
            with pytest.raises(ValueError, match='Remote delivery denied'):
                mod._assert_remote_delivery_eligible(broken)
        run = tmp_path / mod.__name__
        receipt = mod.prepare_remote_job(bundle_dir=bundle, stage='phase_ntop', run_dir=run,
                                         schema_doc=_phase_ntop_schema(mod))
        assert len(receipt['upload_manifest']) == 15
        assert mod.verify_preparation(receipt)['mapping']['certification'] == cert
        posted = []

        def capture(url, *, method, **kwargs):
            posted.append((method, url))
            raise RuntimeError('stop at transport')

        with monkeypatch.context() as mp:
            mp.setattr(mod, '_http_request', capture)
            with pytest.raises(RuntimeError, match='stop at transport'):
                mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456',
                          '--receipt', str(run / 'build_receipt.json')])
            good_zip = io.BytesIO()
            mod.pack_verified_upload(
                good_zip, Path(receipt['upload_dir']), receipt['upload_manifest'],
                json.loads(Path(receipt['inputs_json']).read_text(encoding='utf-8')),
            )
            with pytest.raises(RuntimeError, match='stop at transport'):
                mod.remote_submit(
                    'https://127.0.0.1:1', template=receipt['template'],
                    template_sha256=receipt['template_sha256'],
                    request_id='12345678-1234-4123-8123-123456789abc', stage='phase_ntop',
                    archive=good_zip, token='tok123456',
                )
            custom_dir = tmp_path / (mod.__name__ + '_custom')
            custom_dir.mkdir()
            (custom_dir / 'plate.csv').write_text('x,y\n0,1\n', encoding='utf-8')
            with pytest.raises(RuntimeError, match='stop at transport'):
                mod.submit_remote_build(
                    'http://127.0.0.1:1', token='tok123456', template='custom_plate.ntop',
                    inputs_payload={'inputs': [{'name': 'plate_csv', 'type': 'file_path', 'value': '{{INPUT_DIR}}/plate.csv'}]},
                    bundle_dir=custom_dir,
                )
        assert posted == [
            ('POST', 'http://127.0.0.1:1/v1/jobs'),
            ('POST', 'https://127.0.0.1:1/v1/jobs'),
            ('POST', 'http://127.0.0.1:1/v1/jobs'),
        ]


def test_verify_sealed_v2_bundle_accepts_valid_and_rejects_a06_a07_counterexamples(tmp_path: Path):
    b14 = _write_sealed_bundle(tmp_path / 'b14')
    verified = verify_sealed_v2_bundle(b14)
    assert len(verified['ordered_names']) == 14
    verify_sealed_v2_bundle(b14, expected_provenance_sha256=verified['provenance_sha256'])

    b15 = _write_sealed_bundle(tmp_path / 'b15', with_implicit=True)
    assert len(verify_sealed_v2_bundle(b15)['ordered_names']) == 15

    with pytest.raises(ValueError, match='provenance.json sha256'):
        verify_sealed_v2_bundle(b14, expected_provenance_sha256='0' * 64)

    # Tampered member file fails sha256.
    (b14 / 'phase_x.csv').write_bytes(b'corrupted\n')
    with pytest.raises(ValueError, match='size mismatch|sha256 mismatch'):
        verify_sealed_v2_bundle(b14)

    # Extra unsealed file fails.
    b_extra = _write_sealed_bundle(tmp_path / 'b_extra')
    (b_extra / 'stray.txt').write_text('x', encoding='utf-8')
    with pytest.raises(ValueError, match='do not match sealed ordered_names'):
        verify_sealed_v2_bundle(b_extra)

    # A06: Missing digests even with matching file manifest must fail!
    def _drop_digests(m):
        m.pop('content_sha256', None)
        m.pop('plan_sha256', None)
        m['phase'].pop('phase_plan_sha256', None)

    def _drop_prov_digests(p):
        p.pop('plan_sha256', None)
        p.pop('phase_plan_sha256', None)

    b_nodig = _write_sealed_bundle(tmp_path / 'b_nodig', mutate_mapping=_drop_digests, mutate_prov=_drop_prov_digests)
    with pytest.raises(ValueError, match='Missing or malformed'):
        verify_sealed_v2_bundle(b_nodig)

    # A06: Contradictory QC (export_allowed=True with unresolved/failures) must fail!
    b_qc_bad = _write_sealed_bundle(
        tmp_path / 'b_qc_bad', qc_state='unresolved', qc_failures=['wall_thickness'], qc_unresolved=['boundary_fragment_extent'],
    )
    with pytest.raises(ValueError, match='inconsistent with export_allowed|lists failures'):
        verify_sealed_v2_bundle(b_qc_bad)

    # A06: 14-file bundle with implicit.requested=True must fail!
    b14_imp_req = _write_sealed_bundle(tmp_path / 'b14_imp_req', implicit_requested_override=True)
    with pytest.raises(ValueError, match='implicit.requested'):
        verify_sealed_v2_bundle(b14_imp_req)

    # A06: 15-file bundle with implicit.eligible=False or implicit.qc.state != pass must fail!
    b15_bad = _write_sealed_bundle(tmp_path / 'b15_bad', with_implicit=True, implicit_eligible=False)
    with pytest.raises(ValueError, match='implicit.eligible=true'):
        verify_sealed_v2_bundle(b15_bad)
    b15_qc_fail = _write_sealed_bundle(tmp_path / 'b15_qc_fail', with_implicit=True, implicit_qc_state='fail')
    with pytest.raises(ValueError, match='implicit.qc.state'):
        verify_sealed_v2_bundle(b15_qc_fail)

    # A07: NaN or full_face=2 in ports.csv with valid hashes must fail!
    def _corrupt_ports_nan(d: Path):
        text = (d / 'ports.csv').read_text(encoding='utf-8').replace('A,inlet,x_min,1,0,0,0,', 'A,inlet,x_min,1,0,0,nan,')
        (d / 'ports.csv').write_text(text, encoding='utf-8')

    b_pnan = _write_sealed_bundle(tmp_path / 'b_pnan', mutate_file=_corrupt_ports_nan)
    with pytest.raises(ValueError, match='non-finite'):
        verify_sealed_v2_bundle(b_pnan)

    def _corrupt_ports_ff2(d: Path):
        lines = (d / 'ports.csv').read_text(encoding='utf-8').splitlines()
        lines[1] = lines[1][:-1] + '2'
        (d / 'ports.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    b_pff2 = _write_sealed_bundle(tmp_path / 'b_pff2', mutate_file=_corrupt_ports_ff2)
    with pytest.raises(ValueError, match='full_face must be 0/1'):
        verify_sealed_v2_bundle(b_pff2)

    # A07: NaN in phase_x.csv with recomputed hashes must fail!
    def _corrupt_phase_nan(d: Path):
        lines = (d / 'phase_x.csv').read_text(encoding='utf-8').splitlines()
        lines[0] = '0,0,0,nan'
        (d / 'phase_x.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    b_phnan = _write_sealed_bundle(tmp_path / 'b_phnan', mutate_file=_corrupt_phase_nan)
    with pytest.raises(ValueError, match='non-finite'):
        verify_sealed_v2_bundle(b_phnan)

    # A07: Wrong field_units_by_file and negative/zero wall parameters must fail!
    b_unit = _write_sealed_bundle(
        tmp_path / 'b_unit', mutate_mapping=lambda m: m['field_units_by_file'].__setitem__('grad_phase_x.csv', 'rad/m')
    )
    with pytest.raises(ValueError, match='field_units_by_file'):
        verify_sealed_v2_bundle(b_unit)

    b_neg_r = _write_sealed_bundle(tmp_path / 'b_neg_r', mutate_mapping=lambda m: m['wall'].__setitem__('R_mm', -1.0))
    with pytest.raises(ValueError, match='strictly positive'):
        verify_sealed_v2_bundle(b_neg_r)


def test_compute_port_boxes_mm_valid_a07_nan_and_a10_same_side_overlap():
    dom = [48.0, 24.0, 24.0]
    boxes = compute_port_boxes_mm(_make_ports_crossflow(dom), dom, t_shell_mm=1.5, eta_mm=0.1)
    assert boxes['Ai_lo'] == pytest.approx([-1.6, 0.0, 0.0])
    assert boxes['Ao_hi'] == pytest.approx([49.6, 24.0, 24.0])

    split_ports = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'center_mm': [0, 6, 12], 'ranges_mm': [[0, 0], [1, 11], [1, 23]], 'full_face': False},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'center_mm': [48, 6, 12], 'ranges_mm': [[48, 48], [1, 11], [1, 23]], 'full_face': False},
        {'side': 'B', 'role': 'inlet', 'face': 'x_max', 'flow': [-1, 0, 0], 'center_mm': [48, 18, 12], 'ranges_mm': [[48, 48], [13, 23], [1, 23]], 'full_face': False},
        {'side': 'B', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'center_mm': [0, 18, 12], 'ranges_mm': [[0, 0], [13, 23], [1, 23]], 'full_face': False},
    ]
    split_boxes = compute_port_boxes_mm(split_ports, dom, t_shell_mm=1.5, eta_mm=0.1)
    assert split_boxes['Bo_lo'][1] == 13.0 and split_boxes['Ai_hi'][1] == 11.0

    # A10: Same-side overlapping ports (A_inlet and A_outlet both on x_min) must be rejected!
    same_side_overlap = [dict(p) for p in split_ports]
    same_side_overlap[1] = {'side': 'A', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'ranges_mm': [[0, 0], [1, 11], [1, 23]]}
    with pytest.raises(ValueError, match='overlap or touch'):
        compute_port_boxes_mm(same_side_overlap, dom, t_shell_mm=1.5, eta_mm=0.1)

    # A07: NaN normal coordinates must be rejected!
    nan_norm = [dict(p) for p in split_ports]
    nan_norm[0] = dict(nan_norm[0], ranges_mm=[[float('nan'), float('nan')], [1, 11], [1, 23]])
    with pytest.raises(ValueError, match='non-finite'):
        compute_port_boxes_mm(nan_norm, dom, t_shell_mm=1.5, eta_mm=0.1)


def _shell_schema_doc(template_name: str = 'tpms_shelled_gyroid.ntop', tpl_sha: str = 'c' * 64) -> dict:
    return {
        'exit_code': 0,
        'template': template_name,
        'template_sha256': tpl_sha,
        'input_template': {
            'title': template_name.removesuffix('.ntop'),
            'description': 'Step 3 shelled',
            'inputs': [
                {'name': 'phase_x_csv', 'type': 'file_path', 'value': ''},
                {'name': 'phase_y_csv', 'type': 'file_path', 'value': ''},
                {'name': 'phase_z_csv', 'type': 'file_path', 'value': ''},
                {'name': 'grad_phase_x_csv', 'type': 'file_path', 'value': ''},
                {'name': 'grad_phase_y_csv', 'type': 'file_path', 'value': ''},
                {'name': 'grad_phase_z_csv', 'type': 'file_path', 'value': ''},
                {'name': 'tfield_csv', 'type': 'file_path', 'value': ''},
                {'name': 'Lx_mm', 'type': 'real', 'units': 'm', 'value': 0.0},
                {'name': 'Ly_mm', 'type': 'real', 'units': 'mm', 'value': 0.0},
                {'name': 'Lz_mm', 'type': 'real', 'units': 'mm', 'value': 0.0},
                {'name': 'delta_levelset', 'type': 'real', 'value': 0.0},
                {'name': 'epsG', 'type': 'real', 'value': 0.0},
                {'name': 'Gmax', 'type': 'real', 'value': 0.0},
                {'name': 'R_mm', 'type': 'real', 'units': 'mm', 'value': 0.0},
                {'name': 't_shell_mm', 'type': 'real', 'units': 'mm', 'value': 0.0},
                {'name': 'Ai_lo', 'type': 'point', 'units': 'm', 'value': [0, 0, 0]},
                {'name': 'Ai_hi', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Ao_lo', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Ao_hi', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Bi_lo', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Bi_hi', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Bo_lo', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'Bo_hi', 'type': 'point', 'units': 'mm', 'value': [0, 0, 0]},
                {'name': 'mesh_tol_mm', 'type': 'real', 'units': 'mm', 'value': 0.0},
                {'name': 'output_stl', 'type': 'file_path', 'value': ''},
                {'name': 'probe_in_csv', 'type': 'file_path', 'value': ''},
                {'name': 'probe_out_csv', 'type': 'file_path', 'value': ''},
            ],
        },
    }


def test_prepare_remote_job_strict_a06_a08_a09_contracts(tmp_path: Path):
    bundle = _write_sealed_bundle(tmp_path / 'gyroid_48', topology='Gyroid')
    schema_doc = _shell_schema_doc()
    schema_path = tmp_path / 'shell_schema.json'
    schema_path.write_text(json.dumps(schema_doc), encoding='utf-8')

    run_dir = tmp_path / 'run_shell'
    receipt = prepare_remote_job(
        bundle_dir=bundle,
        stage='shell',
        run_dir=run_dir,
        mesh_tol_mm=0.05,
        t_shell_mm=1.5,
        schema_file=schema_path,
    )
    assert receipt['template'] == 'tpms_shelled_gyroid.ntop'
    assert receipt['template_sha256'] == 'c' * 64
    assert receipt['required_outputs'] == ['FinalBody.stl', 'probe_values.csv']
    assert len(receipt['upload_manifest']) == 15  # 14 bundle files + job_probes.csv
    assert (run_dir / 'upload' / 'job_probes.csv').read_text(encoding='utf-8').splitlines() == ['1,2,3']

    in_doc = json.loads((run_dir / 'inputs.json').read_text(encoding='utf-8'))
    by_name = {item['name']: item['value'] for item in in_doc['inputs']}
    assert by_name['Lx_mm'] == pytest.approx(0.048)
    assert by_name['Ai_lo'] == pytest.approx([-0.0016, 0.0, 0.0])

    # A09: Modifying staged upload file after prepare must fail upload_manifest verification!
    (run_dir / 'upload' / 'job_probes.csv').write_text('9,9,9\n', encoding='utf-8')
    with pytest.raises(ValueError, match='changed since prepare'):
        submit_remote_build(
            'http://127.0.0.1:1', token='tok123456', template=receipt['template'],
            inputs_payload=in_doc, bundle_dir=Path(receipt['upload_dir']),
            upload_manifest=receipt['upload_manifest'],
        )

    # A08: Dropping probe_in_csv/probe_out_csv from shell schema (25 inputs instead of 27) must fail!
    no_probe = _shell_schema_doc()
    no_probe['input_template']['inputs'] = [x for x in no_probe['input_template']['inputs'] if x['name'] not in ('probe_in_csv', 'probe_out_csv')]
    p_np = tmp_path / 'no_probe.json'
    p_np.write_text(json.dumps(no_probe), encoding='utf-8')
    with pytest.raises(ValueError, match='missing required inputs'):
        prepare_remote_job(bundle_dir=bundle, stage='shell', run_dir=tmp_path / 'r_np', schema_file=p_np)

    # A08: Extra implicit_csv in shell schema (28 inputs) must fail!
    extra_imp = _shell_schema_doc()
    extra_imp['input_template']['inputs'].append({'name': 'implicit_csv', 'type': 'file_path', 'value': ''})
    p_ex = tmp_path / 'extra_imp.json'
    p_ex.write_text(json.dumps(extra_imp), encoding='utf-8')
    with pytest.raises(ValueError, match='unexpected input'):
        prepare_remote_job(bundle_dir=bundle, stage='shell', run_dir=tmp_path / 'r_ex', schema_file=p_ex)

    # A08: Wrong units (empty Lx_mm units, Gmax units='mm') or wrong type (Ai_lo type='real') must fail!
    for mut_name, mut_fn in (
        ('empty_lx_units', lambda s: next(x for x in s['input_template']['inputs'] if x['name'] == 'Lx_mm').__setitem__('units', '')),
        ('ai_real_type', lambda s: next(x for x in s['input_template']['inputs'] if x['name'] == 'Ai_lo').__setitem__('type', 'real')),
        ('gmax_mm_units', lambda s: next(x for x in s['input_template']['inputs'] if x['name'] == 'Gmax').__setitem__('units', 'mm')),
        ('wrong_tpl_name', lambda s: s.__setitem__('template', 'tpms_shelled_diamond.ntop')),
        ('missing_tpl_sha', lambda s: s.__setitem__('template_sha256', '')),
    ):
        bad_s = _shell_schema_doc()
        mut_fn(bad_s)
        sp = tmp_path / f'{mut_name}.json'
        sp.write_text(json.dumps(bad_s), encoding='utf-8')
        with pytest.raises(ValueError):
            prepare_remote_job(bundle_dir=bundle, stage='shell', run_dir=tmp_path / f'r_{mut_name}', schema_file=sp)

    # A06: allow_screening permits ONLY stage=phase with coverage=screening (rejects unresolved & shell!).
    b_screen = _write_sealed_bundle(tmp_path / 'screen_only', coverage='screening')
    phase_schema = _shell_schema_doc('tpms_phase_gyroid.ntop', 'd' * 64)
    phase_schema['input_template']['inputs'] = [
        x for x in phase_schema['input_template']['inputs']
        if x['name'] not in {'t_shell_mm', 'Ai_lo', 'Ai_hi', 'Ao_lo', 'Ao_hi', 'Bi_lo', 'Bi_hi', 'Bo_lo', 'Bo_hi'}
    ]
    p_ph = tmp_path / 'phase_schema.json'
    p_ph.write_text(json.dumps(phase_schema), encoding='utf-8')

    with pytest.raises(ValueError, match='full_voxel QC is required'):
        prepare_remote_job(bundle_dir=b_screen, stage='shell', run_dir=tmp_path / 's1', schema_file=schema_path, allow_screening=True)
    with pytest.raises(ValueError, match='full_voxel QC is required'):
        prepare_remote_job(bundle_dir=b_screen, stage='phase', run_dir=tmp_path / 's2', schema_file=p_ph)
    ok_prev = prepare_remote_job(
        bundle_dir=b_screen, stage='phase', run_dir=tmp_path / 's3', schema_file=p_ph,
        expected_template_sha256='d' * 64, allow_screening=True,
    )
    assert ok_prev['stage'] == 'phase'
    assert ok_prev['required_outputs'] == ['CoreBody.stl', 'probe_values.csv']

    b_unres = _write_sealed_bundle(tmp_path / 'unres_cov', coverage='unresolved')
    with pytest.raises(ValueError, match='coverage'):
        prepare_remote_job(bundle_dir=b_unres, stage='phase', run_dir=tmp_path / 's4', schema_file=p_ph, allow_screening=True)


def test_r2_03_04_05_06_qc_evidence_physical_fields_upload_toctou_and_receipt_binding(tmp_path: Path, monkeypatch):
    from engineering.scripts import ntop_remote as mod

    # R2-03: Top-level full_voxel masking screening sampling or insufficient checked_counts must fail!
    def _mask_screening(m):
        m['qc']['sampling']['coverage'] = 'screening'
        m['qc']['sampling']['counts'] = [2, 2, 2]
        m['qc']['sampling']['voxels'] = 8
        m['qc']['checked_counts'] = [2, 2, 2]

    b_fake_full = _write_sealed_bundle(tmp_path / 'r2_03_fake_full', mutate_mapping=_mask_screening)
    with pytest.raises(ValueError, match='qc.sampling.coverage|checked_counts'):
        verify_sealed_v2_bundle(b_fake_full)

    # R4-04: Over-budget 2x refinement on 48mm (8*17.48M = 139.87M > 64M offline extra budget) MUST FAIL!
    def _overbudget_refined_full(m):
        m['qc']['checked_counts'] = [824, 412, 412]
        m['qc']['refinement_voxels'] = 824 * 412 * 412
        for adj in ('6', '26'):
            for ph in ('A', 'B', 'S', 'void'):
                m['qc']['components'][adj][ph]['voxels'] *= 8

    b_over_ref = _write_sealed_bundle(tmp_path / 'r2_03_ref_full', mutate_mapping=_overbudget_refined_full)
    with pytest.raises(ValueError, match='64,000,000'):
        verify_sealed_v2_bundle(b_over_ref)

    # R2-04: Negative t, L <= 2t, NaN in Lfield.csv, mismatched wall.R_mm vs formula.R, missing units/jacobian_rows.
    def _neg_t(d: Path):
        lines = (d / 'tfield.csv').read_text(encoding='utf-8').splitlines()
        lines[0] = '0,0,0,-0.4'
        (d / 'tfield.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='L > 2\\*t > 0'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r2_04_neg_t', mutate_file=_neg_t))

    def _l_le_2t(d: Path):
        lines = (d / 'Lfield.csv').read_text(encoding='utf-8').splitlines()
        lines[0] = '0,0,0,0.8'
        (d / 'Lfield.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='L > 2\\*t > 0'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r2_04_l_le_2t', mutate_file=_l_le_2t))

    def _nan_l(d: Path):
        lines = (d / 'Lfield.csv').read_text(encoding='utf-8').splitlines()
        lines[1] = lines[1].rsplit(',', 1)[0] + ',nan'
        (d / 'Lfield.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='non-finite'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r2_04_nan_l', mutate_file=_nan_l))

    def _bad_r_mismatch(m):
        m['wall']['R_mm'] = 0.01

    with pytest.raises(ValueError, match='wall.R_mm'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r2_04_r_mismatch', mutate_mapping=_bad_r_mismatch))

    def _drop_units_and_jac(m):
        m.pop('field_units_by_file', None)
        m['phase'].pop('jacobian_rows', None)

    with pytest.raises(ValueError, match='field_units_by_file|jacobian_rows'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r2_04_no_units', mutate_mapping=_drop_units_and_jac))

    # R2-05: Mutating staged phase_x.csv during shutil.copy2 MUST be caught inside prepare_remote_job!
    clean_b = _write_sealed_bundle(tmp_path / 'r2_05_clean')
    schema_path = tmp_path / 'r2_05_schema.json'
    schema_path.write_text(json.dumps(_shell_schema_doc()), encoding='utf-8')

    real_copy2 = mod.shutil.copy2

    def _tamper_copy2(src, dst, *args, **kwargs):
        out = real_copy2(src, dst, *args, **kwargs)
        if Path(src).name == 'phase_x.csv':
            lines = Path(dst).read_text(encoding='utf-8').splitlines()
            lines[0] = '0,0,0,0.4'
            Path(dst).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        return out

    with monkeypatch.context() as mp:
        mp.setattr(mod.shutil, 'copy2', _tamper_copy2)
        with pytest.raises(ValueError, match="Staged upload file 'phase_x.csv' diverged"):
            prepare_remote_job(bundle_dir=clean_b, stage='shell', run_dir=tmp_path / 'r2_05_run', schema_file=schema_path)

    # R2-05 & R2-06: Receipt tampering (empty template_sha256, dropped required_outputs, mutated upload, mismatched poll job_id, empty outputs).
    good_run = tmp_path / 'r2_06_good_run'
    receipt = prepare_remote_job(bundle_dir=clean_b, stage='shell', run_dir=good_run, schema_file=schema_path)
    receipt_path = good_run / 'build_receipt.json'
    http_calls: list[str] = []

    def _fail_if_called(url, *args, **kwargs):
        http_calls.append(url)
        raise AssertionError(f'HTTP must not be called on invalid receipt/upload: {url}')

    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', _fail_if_called)
        # Missing required_outputs in receipt must be rejected before any HTTP call!
        bad_r1 = dict(receipt)
        bad_r1.pop('required_outputs')
        p_r1 = tmp_path / 'r1.json'
        p_r1.write_text(json.dumps(bad_r1), encoding='utf-8')
        with pytest.raises(SystemExit, match='required_outputs'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(p_r1)])

        # Empty template_sha256 in receipt must be rejected before any HTTP call!
        bad_r2 = dict(receipt, template_sha256='')
        p_r2 = tmp_path / 'r2.json'
        p_r2.write_text(json.dumps(bad_r2), encoding='utf-8')
        with pytest.raises(SystemExit, match='template_sha256'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(p_r2)])

        # Mutating an upload file before submit must be rejected with ZERO HTTP requests!
        orig_px = (good_run / 'upload' / 'phase_x.csv').read_bytes()
        (good_run / 'upload' / 'phase_x.csv').write_bytes(orig_px + b' ')
        try:
            with pytest.raises(ValueError, match='changed since prepare'):
                mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(receipt_path)])
        finally:
            (good_run / 'upload' / 'phase_x.csv').write_bytes(orig_px)
    assert http_calls == []

    # R2-06: Poll response swapping job_id from 'orig' to 'unit-local' MUST fail!
    call_seq = {'n': 0}

    def _mock_swap_job_id(url, *args, **kwargs):
        call_seq['n'] += 1
        if call_seq['n'] == 1:
            return 202, json.dumps({
                'job_id': 'orig',
                'state': 'queued',
                'template': receipt['template'],
                'template_sha256': receipt['template_sha256'],
            }).encode('utf-8')
        return 200, json.dumps({
            'job_id': 'unit-local',
            'state': 'completed',
            'exit_code': 0,
            'template': receipt['template'],
            'template_sha256': receipt['template_sha256'],
            'output_json': {'outputs': [{'name': 'FinalVolume', 'value': 100.0}]},
            'output_files': [
                {'name': 'FinalBody.stl', 'bytes': 84, 'sha256': '1' * 64},
                {'name': 'probe_values.csv', 'bytes': 64, 'sha256': '2' * 64},
            ],
        }).encode('utf-8')

    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', _mock_swap_job_id)
        mp.setattr(mod.time, 'sleep', lambda _s: None)
        with pytest.raises(RuntimeError, match='job_id'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(receipt_path)])

    # P2 #4 / R2-06: output_json={'outputs': []} with require_output_json=True MUST fail!
    def _mock_empty_outputs(url, *args, **kwargs):
        return 200, json.dumps({
            'job_id': 'orig',
            'state': 'completed',
            'exit_code': 0,
            'template': receipt['template'],
            'template_sha256': receipt['template_sha256'],
            'output_json': {'outputs': []},
            'output_files': [
                {'name': 'FinalBody.stl', 'bytes': 84, 'sha256': '1' * 64},
                {'name': 'probe_values.csv', 'bytes': 64, 'sha256': '2' * 64},
            ],
        }).encode('utf-8')

    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', _mock_empty_outputs)
        mp.setattr(mod.time, 'sleep', lambda _s: None)
        with pytest.raises(RuntimeError, match='non-empty outputs'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(receipt_path)])


def test_r3_04_05_06_quadratic_tmin_qc_contradictions_lt_rows_and_receipt_crosscheck(tmp_path: Path, monkeypatch):
    import numpy as np
    from engineering.scripts import ntop_remote as mod
    from tm1.applications.optimization import ntop_mapping as nt
    from tm1.physical_models.continuous_field import ContinuousFieldConfig

    # R3-04: Valid production quadratic B-spline varied-wall bundles where Bernstein t_min < CSV min(t) MUST PASS!
    for case_tag, t_row, n_axis in (('quad17', [0.59, 0.55, 0.59], 17), ('quad25', [0.565, 0.56, 0.565], 25)):
        dom_m = 0.007
        ctrl_xy = np.linspace(0.0, dom_m, 3)
        l_ctrl = np.full((3, 3), 7.0, dtype=np.float64)
        t_ctrl = np.repeat(np.array(t_row, dtype=np.float64)[:, None], 3, axis=1)
        fc = ContinuousFieldConfig(
            ctrl_x=ctrl_xy, ctrl_y=ctrl_xy, L_ctrl=l_ctrl, t_ctrl=t_ctrl,
            tpms_type='Gyroid', k_s=20.0, L_domain=dom_m, H_domain=dom_m,
            spline_order=2,
        )
        cfg = {
            'geometry': {'L_dom_m': dom_m, 'H_dom_m': dom_m, 'Lz_m': dom_m},
            'solver': {'Nx': 4, 'Ny': 4, 'Nz': 4},
            'boundary': {'flow_arrangement': 'crossflow'},
            'tpms': {'type': 'Gyroid', 'L_mm': 7.0, 't_mm': 0.55},
        }
        from tm1.physical_models.tpms_phase import from_control_field
        from tm1.postprocess.lattice_qc import quality_check
        from tm1.applications.optimization.ntop_formula import parameters as formula_params

        phase = from_control_field(fc, counts=(n_axis, n_axis, n_axis), depth_mm=7.0, workers=2)
        assert phase.t_min < float(phase.t.min()), 'Expected Bernstein lower bound strictly below nodal min(t)'
        ports = _make_ports_crossflow([7.0, 7.0, 7.0])
        qc = quality_check(phase, ports=ports)
        assert qc['export_allowed'] is True
        bdir = tmp_path / f'r3_04_{case_tag}'
        bdir.mkdir()
        # Write exact production-style bundle matching phase.t_min < fields.t.min_mm
        counts = list(phase.L.shape)
        zz, yy, xx = np.meshgrid(phase.axes[2], phase.axes[1], phase.axes[0], indexing='ij')
        pts = np.column_stack((xx.ravel(), yy.ravel(), zz.ravel()))
        l_flat = phase.L.transpose(2, 1, 0).ravel()
        t_flat = phase.t.transpose(2, 1, 0).ravel()
        for fname, col in (
            ('Lfield.csv', l_flat),
            ('tfield.csv', t_flat),
            ('phase_x.csv', phase.P[..., 0].transpose(2, 1, 0).ravel()),
            ('phase_y.csv', phase.P[..., 1].transpose(2, 1, 0).ravel()),
            ('phase_z.csv', phase.P[..., 2].transpose(2, 1, 0).ravel()),
        ):
            np.savetxt(bdir / fname, np.column_stack((pts, col)), delimiter=',', fmt='%.17g')
        for axis_i, fname in enumerate(('grad_phase_x.csv', 'grad_phase_y.csv', 'grad_phase_z.csv')):
            g_arr = phase.J[..., axis_i, :].transpose(2, 1, 0, 3).reshape(-1, 3)
            np.savetxt(bdir / fname, np.column_stack((pts, g_arr)), delimiter=',', fmt='%.17g')
        (bdir / 'geometry.csv').write_bytes(b'x_mm,y_mm,z_mm,L_mm,t_mm\n0,0,0,7,0.55\n')
        (bdir / 'controls.csv').write_bytes(b'x_mm,y_mm,z_mm,L_mm,t_mm\n0,0,0,7,0.55\n')
        (bdir / 'ntop_formula_zh.md').write_bytes(b'# formula\n')
        p_lines = [nt.PORTS]
        for p in ports:
            vals = [*p['flow'], *p['center_mm'], *(x for pair in p['ranges_mm'] for x in pair), int(p['full_face'])]
            p_lines.append(','.join([p['side'], p['role'], p['face'], *(f'{x:.17g}' for x in vals)]))
        (bdir / 'ports.csv').write_bytes(('\n'.join(p_lines) + '\n').encode('utf-8'))
        base_names = [
            'Lfield.csv', 'tfield.csv', 'geometry.csv', 'controls.csv', 'ports.csv',
            'phase_x.csv', 'phase_y.csv', 'phase_z.csv',
            'grad_phase_x.csv', 'grad_phase_y.csv', 'grad_phase_z.csv', 'ntop_formula_zh.md',
        ]
        units = {
            'Lfield.csv': 'mm', 'tfield.csv': 'mm', 'geometry.csv': 'mm', 'controls.csv': 'mm', 'ports.csv': 'mm',
            'phase_x.csv': 'rad', 'phase_y.csv': 'rad', 'phase_z.csv': 'rad',
            'grad_phase_x.csv': 'rad/mm', 'grad_phase_y.csv': 'rad/mm', 'grad_phase_z.csv': 'rad/mm',
        }
        implicit_doc = {'requested': False, 'eligible': False, 'requested_counts': None, 'qc': {'state': 'not_checked'}}
        f_doc = formula_params(phase, qc, implicit_doc)
        mapping_base = {
            'format': 'tm1.ntop-reverse-mapping/2',
            'coordinate_units': 'mm',
            'domain_mm': [7.0, 7.0, 7.0],
            'counts': counts,
            'ports': ports,
            'fields': {
                'L': {'min_mm': float(phase.L.min()), 'max_mm': float(phase.L.max())},
                't': {'min_mm': float(phase.t.min()), 'max_mm': float(phase.t.max())},
            },
            'field_units_by_file': units,
            'tpms': {'topology': 'Gyroid', 'delta_levelset': 0.0},
            'phase': {'phase_plan_sha256': phase.phase_plan_sha256, 'jacobian_rows': ['x', 'y', 'z'], 'phase_units': 'rad', 'gradient_units': 'rad/mm'},
            'wall': {
                'delta': 0.0, 'epsG': phase.eps_g, 'Gmax': phase.g_max, 'R_mm': phase.radius,
                'residual_limit_mm': 1e-4 * phase.t_min, 'tangent_limit_mm': 1e-3 * phase.t_min,
            },
            'qc': qc,
            'implicit': implicit_doc,
            'formula': f_doc,
            'ordered_names': [*base_names, 'ntop_mapping.json', 'provenance.json'],
            'content_sha256': '__AUTO__',
            'plan_sha256': '__AUTO__',
        }
        prov_base = {
            'format': 'tm1.ntop-provenance/2',
            'mapping': 'ntop_mapping.json',
            'phase_plan_sha256': phase.phase_plan_sha256,
            'plan_sha256': '__AUTO__',
        }
        _seal_bundle_docs(bdir, base_names, mapping_base, prov_base)
        ver = verify_sealed_v2_bundle(bdir)
        assert ver['mapping']['formula']['t_min'] == pytest.approx(phase.t_min)
        _ = cfg

    # R3-04 negatives: formula.t_min <= 0 or formula.t_min > CSV min(t) MUST FAIL!
    with pytest.raises(ValueError, match='formula.t_min'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_04_neg', mutate_mapping=lambda m: m['formula'].__setitem__('t_min', 0.0)))
    with pytest.raises(ValueError, match='formula.t_min'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_04_hi', mutate_mapping=lambda m: m['formula'].__setitem__('t_min', 0.50)))

    # R3-05: Fake equal [2,2,2] counts, >512M / non-uniform checked_counts, and core/wall fail contradiction MUST ALL FAIL!
    def _r3_05_tiny(m):
        m['qc']['sampling']['required_counts'] = [2, 2, 2]
        m['qc']['sampling']['counts'] = [2, 2, 2]
        m['qc']['sampling']['required_voxels'] = 8
        m['qc']['sampling']['voxels'] = 8
        m['qc']['sampling']['resolution_mm'] = [24.0, 12.0, 12.0]
        m['qc']['checked_counts'] = [2, 2, 2]
        for adj in ('6', '26'):
            m['qc']['components'][adj]['A']['voxels'] = 3
            m['qc']['components'][adj]['A']['main']['voxels'] = 3
            m['qc']['components'][adj]['B']['voxels'] = 3
            m['qc']['components'][adj]['B']['main']['voxels'] = 3
            m['qc']['components'][adj]['S']['voxels'] = 2
            m['qc']['components'][adj]['S']['main']['voxels'] = 2
            m['qc']['components'][adj]['void']['voxels'] = 6
            m['qc']['components'][adj]['void']['main']['voxels'] = 3
            m['qc']['components'][adj]['void']['fragments'][0]['voxels'] = 3

    with pytest.raises(ValueError, match='physical resolution lower bound'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_05_tiny', mutate_mapping=_r3_05_tiny))

    def _r3_05_huge(m):
        m['qc']['checked_counts'] = [26368, 206, 206]

    with pytest.raises(ValueError, match='exceeds offline 512,000,000|scale ratios'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_05_huge', mutate_mapping=_r3_05_huge))

    def _r3_05_wall_fail(m):
        m['qc']['core'] = 'fail'
        m['qc']['wall'] = {'state': 'fail', 'certified': False, 'unresolved_count': 1}

    with pytest.raises(ValueError, match='missing or failing core'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_05_wall', mutate_mapping=_r3_05_wall_fail))

    def _r3_05_comp_mismatch(m):
        m['qc']['components']['6']['A']['voxels'] = 10

    with pytest.raises(ValueError, match='A\\+B\\+S'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_05_comp', mutate_mapping=_r3_05_comp_mismatch))

    # R3-06: Extra row in Lfield.csv (with NaN or valid) and 3e-6 mm coordinate drift MUST FAIL in verify_sealed_v2_bundle!
    def _r3_06_extra_l(d: Path):
        (d / 'Lfield.csv').write_bytes((d / 'Lfield.csv').read_bytes() + b'48,24,24,nan\n')

    with pytest.raises(ValueError, match='unequal row counts'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_06_extra_l', mutate_file=_r3_06_extra_l))

    def _r3_06_extra_t(d: Path):
        (d / 'tfield.csv').write_bytes((d / 'tfield.csv').read_bytes() + b'48,24,24,0.45\n')

    with pytest.raises(ValueError, match='unequal row counts'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_06_extra_t', mutate_file=_r3_06_extra_t))

    def _r3_06_coord_drift(d: Path):
        lines = (d / 'Lfield.csv').read_text(encoding='utf-8').splitlines()
        parts = lines[1].split(',')
        parts[0] = f'{float(parts[0]) + 3e-6:.17g}'
        lines[1] = ','.join(parts)
        (d / 'Lfield.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='does not match x-fastest grid|coordinate mismatch'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r3_06_drift', mutate_file=_r3_06_coord_drift))

    # P2 #4: Malformed output_json shapes (null outputs, missing outputs, empty item dict) MUST FAIL!
    good_b = _write_sealed_bundle(tmp_path / 'p2_good_b')
    schema_p = tmp_path / 'p2_schema.json'
    schema_p.write_text(json.dumps(_shell_schema_doc()), encoding='utf-8')
    run_good = tmp_path / 'p2_run_good'
    rec_good = prepare_remote_job(bundle_dir=good_b, stage='shell', run_dir=run_good, schema_file=schema_p)
    for bad_out in ({'outputs': None}, {'other': 1}, {'outputs': [{}]}, {'outputs': [{'name': 'V', 'value': []}]}):
        def _mock_bad(url, *args, _bo=bad_out, **kwargs):
            return 200, json.dumps({
                'job_id': 'orig', 'state': 'completed', 'exit_code': 0,
                'template': rec_good['template'], 'template_sha256': rec_good['template_sha256'],
                'output_json': _bo,
                'output_files': [
                    {'name': 'FinalBody.stl', 'bytes': 84, 'sha256': '1' * 64},
                    {'name': 'probe_values.csv', 'bytes': 64, 'sha256': '2' * 64},
                ],
            }).encode('utf-8')
        with monkeypatch.context() as mp:
            mp.setattr(mod, '_http_request', _mock_bad)
            mp.setattr(mod.time, 'sleep', lambda _s: None)
            with pytest.raises(RuntimeError):
                mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(run_good / 'build_receipt.json')])

    # Boundary Note #2: Swapping inputs_json + inputs_sha256 from a split-window run into a crossflow receipt MUST FAIL with 0 HTTP calls!
    split_ports = [
        {'side': 'A', 'role': 'inlet', 'face': 'x_min', 'flow': [1, 0, 0], 'center_mm': [0, 6, 12], 'ranges_mm': [[0, 0], [1, 11], [1, 23]], 'full_face': False},
        {'side': 'A', 'role': 'outlet', 'face': 'x_max', 'flow': [1, 0, 0], 'center_mm': [48, 6, 12], 'ranges_mm': [[48, 48], [1, 11], [1, 23]], 'full_face': False},
        {'side': 'B', 'role': 'inlet', 'face': 'x_max', 'flow': [-1, 0, 0], 'center_mm': [48, 18, 12], 'ranges_mm': [[48, 48], [13, 23], [1, 23]], 'full_face': False},
        {'side': 'B', 'role': 'outlet', 'face': 'x_min', 'flow': [-1, 0, 0], 'center_mm': [0, 18, 12], 'ranges_mm': [[0, 0], [13, 23], [1, 23]], 'full_face': False},
    ]
    b_split = _write_sealed_bundle(tmp_path / 'bn2_split', ports=split_ports)
    run_split = tmp_path / 'bn2_run_split'
    rec_split = prepare_remote_job(bundle_dir=b_split, stage='shell', run_dir=run_split, schema_file=schema_p)
    swapped = dict(rec_good, inputs_json=rec_split['inputs_json'], inputs_sha256=rec_split['inputs_sha256'])
    p_swap = tmp_path / 'bn2_swapped.json'
    p_swap.write_text(json.dumps(swapped), encoding='utf-8')
    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', lambda *a, **k: (_ for _ in ()).throw(AssertionError('HTTP must not be called')))
        with pytest.raises(SystemExit, match='port box'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(p_swap)])


def test_r4_03_04_05_qc_components_refinement_budget_cross_map_drift_and_same_size_swap(tmp_path: Path, monkeypatch):
    from engineering.scripts import ntop_remote as mod

    # R4-03: Cross-flow mixed_roots (6-adj, 26-adj, both), blocked port, internal island, 6/26 count mismatch,
    # missing S / missing core / missing wall / integer 0 certified MUST ALL FAIL!
    for tag, mut_fn in (
        ('mixed6', lambda m: m['qc']['components']['6']['void'].__setitem__('mixed_roots', 1)),
        ('mixed26', lambda m: m['qc']['components']['26']['void'].__setitem__('mixed_roots', 1)),
        ('blocked_p0', lambda m: m['qc']['ports'][0].__setitem__('connected_mm2', 0.0)),
        ('island_a', lambda m: m['qc']['components']['6']['A'].__setitem__('internal', 1)),
        ('diag_b', lambda m: m['qc']['components']['26']['B'].__setitem__('count', 2)),
        ('drop_s', lambda m: m['qc']['components']['6'].pop('S')),
        ('drop_core', lambda m: m['qc'].pop('core')),
        ('drop_wall', lambda m: m['qc'].pop('wall')),
        ('drop_res', lambda m: m['qc']['sampling'].pop('resolution_mm')),
        ('int_cert', lambda m: m['qc']['wall'].__setitem__('certified', 0)),
    ):
        with pytest.raises(ValueError):
            verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / f'r4_03_{tag}', mutate_mapping=mut_fn))

    # R4-04: Small 7mm domain (47^3 = 103,823) valid 2x (8*N) & valid 4x (72*N) PASS,
    # while 4x missing the intermediate 2x cost (64*N < 72*N) or missing refinement_voxels FAILS!
    dom7 = [7.0, 7.0, 7.0]

    def _set_7mm_qc(m, scale: int, ref_vox: int | None):
        base = [47, 47, 47]
        chk = [scale * n for n in base]
        tot = chk[0] * chk[1] * chk[2]
        va = tot // 3
        vb = tot // 3
        vs = tot - va - vb
        m['qc']['sampling'].update({
            'required_counts': base, 'required_voxels': base[0] ** 3,
            'counts': base, 'voxels': base[0] ** 3,
            'resolution_mm': [7.0 / n for n in base],
        })
        m['qc']['checked_counts'] = chk
        if ref_vox is None:
            m['qc'].pop('refinement_voxels', None)
        else:
            m['qc']['refinement_voxels'] = ref_vox
        for adj in ('6', '26'):
            m['qc']['components'][adj]['A']['voxels'] = va
            m['qc']['components'][adj]['A']['main']['voxels'] = va
            m['qc']['components'][adj]['B']['voxels'] = vb
            m['qc']['components'][adj]['B']['main']['voxels'] = vb
            m['qc']['components'][adj]['S']['voxels'] = vs
            m['qc']['components'][adj]['S']['main']['voxels'] = vs
            m['qc']['components'][adj]['void']['voxels'] = va + vb
            m['qc']['components'][adj]['void']['main']['voxels'] = va
            m['qc']['components'][adj]['void']['fragments'][0]['voxels'] = vb

    n7 = 47 ** 3
    verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_04_2x_ok', domain_mm=dom7, mutate_mapping=lambda m: _set_7mm_qc(m, 2, 8 * n7)))
    verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_04_4x_ok', domain_mm=dom7, mutate_mapping=lambda m: _set_7mm_qc(m, 4, 72 * n7)))
    with pytest.raises(ValueError, match='cumulative 4x minimum'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_04_4x_short', domain_mm=dom7, mutate_mapping=lambda m: _set_7mm_qc(m, 4, 64 * n7)))
    with pytest.raises(ValueError, match='refinement_voxels'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_04_no_ref', domain_mm=dom7, mutate_mapping=lambda m: _set_7mm_qc(m, 2, None)))

    # R4-05: Opposite +/-7.5e-8 mm offsets on phase_x vs Lfield (or phase_y) MUST FAIL at verify_sealed_v2_bundle!
    def _r4_05_opp_l(d: Path):
        for fname, delta in (('phase_x.csv', +7.5e-8), ('Lfield.csv', -7.5e-8)):
            lines = (d / fname).read_text(encoding='utf-8').splitlines()
            parts = lines[1].split(',')
            parts[0] = f'{float(parts[0]) + delta:.17g}'
            lines[1] = ','.join(parts)
            (d / fname).write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='coordinate mismatch against phase_x.csv'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_05_opp_l', mutate_file=_r4_05_opp_l))

    def _r4_05_opp_py(d: Path):
        for fname, delta in (('phase_x.csv', +7.5e-8), ('phase_y.csv', -7.5e-8)):
            lines = (d / fname).read_text(encoding='utf-8').splitlines()
            parts = lines[1].split(',')
            parts[0] = f'{float(parts[0]) + delta:.17g}'
            lines[1] = ','.join(parts)
            (d / fname).write_text('\n'.join(lines) + '\n', encoding='utf-8')

    with pytest.raises(ValueError, match='coordinate mismatch against phase_x.csv'):
        verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / 'r4_05_opp_py', mutate_file=_r4_05_opp_py))

    # P2 #4: Swapping same-size Diamond inputs.json (different Gmax) into Gyroid receipt, or "NaN" scalar, MUST FAIL!
    b_g = _write_sealed_bundle(tmp_path / 'p2_g', topology='Gyroid')
    b_d = _write_sealed_bundle(
        tmp_path / 'p2_d', topology='Diamond',
        mutate_mapping=lambda m: (m['wall'].__setitem__('Gmax', 2.27), m['formula'].__setitem__('Gmax', 2.27)),
    )
    sg = tmp_path / 'sg.json'
    sd = tmp_path / 'sd.json'
    sg.write_text(json.dumps(_shell_schema_doc('tpms_shelled_gyroid.ntop', 'c' * 64)), encoding='utf-8')
    sd.write_text(json.dumps(_shell_schema_doc('tpms_shelled_diamond.ntop', 'd' * 64)), encoding='utf-8')
    rg = prepare_remote_job(bundle_dir=b_g, stage='shell', run_dir=tmp_path / 'rg', schema_file=sg)
    rd = prepare_remote_job(bundle_dir=b_d, stage='shell', run_dir=tmp_path / 'rd', schema_file=sd)
    swap_gmax = dict(rg, inputs_json=rd['inputs_json'], inputs_sha256=rd['inputs_sha256'])
    p_sg = tmp_path / 'swap_gmax.json'
    p_sg.write_text(json.dumps(swap_gmax), encoding='utf-8')
    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', lambda *a, **k: (_ for _ in ()).throw(AssertionError('HTTP must not be called')))
        with pytest.raises(SystemExit, match='Gmax'):
            mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(p_sg)])

    # P2 #3: Reject {}, "", "  ", false, [""], [0, 0], 0, "NaN", [[]] in output_json values!
    for bad_val in ({}, '', '   ', False, [''], [0.0, 0.0], 0.0, 'NaN', [[]]):
        def _mock_bv(url, *args, _v=bad_val, **kwargs):
            return 200, json.dumps({
                'job_id': 'orig', 'state': 'completed', 'exit_code': 0,
                'template': rg['template'], 'template_sha256': rg['template_sha256'],
                'output_json': {'outputs': [{'name': 'Vol', 'value': _v}]},
                'output_files': [
                    {'name': 'FinalBody.stl', 'bytes': 84, 'sha256': '1' * 64},
                    {'name': 'probe_values.csv', 'bytes': 64, 'sha256': '2' * 64},
                ],
            }).encode('utf-8')
        with monkeypatch.context() as mp:
            mp.setattr(mod, '_http_request', _mock_bv)
            mp.setattr(mod.time, 'sleep', lambda _s: None)
            with pytest.raises(RuntimeError):
                mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(tmp_path / 'rg' / 'build_receipt.json')])

    # R5-02 & R5-03: Swapped crossflow QC into split-window, port mismatch, main port_area=0 / port_mask=14,
    # void.main.seed_mask=3, void.count=1, touches_box=0 / None, 26-adj internal=1 / voxel shift MUST ALL FAIL!
    for tag, mut_fn in (
        ('r5_02_face', lambda m: m['qc']['ports'][2].__setitem__('face', 'x_max')),
        ('r5_02_dup_ai', lambda m: m['qc']['ports'].__setitem__(1, dict(m['qc']['ports'][0]))),
        ('r5_02_area_over', lambda m: m['qc']['ports'][0].__setitem__('own_mm2', 2000.0)),
        ('r5_02_main_pa0', lambda m: (
            m['qc']['components']['6']['A']['main']['port_area_mm2'].__setitem__(0, 0.0),
            m['qc']['components']['6']['A']['main'].__setitem__('port_mask', 14),
        )),
        ('r5_02_main26_pa0', lambda m: (
            m['qc']['components']['26']['A']['main']['port_area_mm2'].__setitem__(0, 0.0),
            m['qc']['components']['26']['A']['main'].__setitem__('port_mask', 14),
        )),
        ('r5_03_void_int1', lambda m: m['qc']['components']['6']['void'].__setitem__('internal', 1)),
        ('r6_p2_mr_6A', lambda m: m['qc']['components']['6']['A'].__setitem__('mixed_roots', 1)),
        ('r6_p2_mr_6B', lambda m: m['qc']['components']['6']['B'].__setitem__('mixed_roots', 1)),
        ('r6_p2_mr_6S', lambda m: m['qc']['components']['6']['S'].__setitem__('mixed_roots', 1)),
        ('r6_p2_mr_26A', lambda m: m['qc']['components']['26']['A'].__setitem__('mixed_roots', 1)),
        ('r6_p2_mr_26B', lambda m: m['qc']['components']['26']['B'].__setitem__('mixed_roots', 1)),
        ('r6_p2_mr_26S', lambda m: m['qc']['components']['26']['S'].__setitem__('mixed_roots', 1)),
        ('r5_03_seed3_6', lambda m: m['qc']['components']['6']['void']['main'].__setitem__('seed_mask', 3)),
        ('r5_03_seed3_26', lambda m: m['qc']['components']['26']['void']['main'].__setitem__('seed_mask', 3)),
        ('r5_03_vcnt1', lambda m: m['qc']['components']['6']['void'].__setitem__('count', 1)),
        ('r5_03_tb_int0', lambda m: m['qc']['components']['6']['A']['main'].__setitem__('touches_box', 0)),
        ('r5_03_main_none', lambda m: m['qc']['components']['6']['A'].__setitem__('main', None)),
        ('r5_03_int26', lambda m: m['qc']['components']['26']['A'].__setitem__('internal', 1)),
        ('r5_03_vox26_shift', lambda m: (
            m['qc']['components']['26']['A'].__setitem__('voxels', m['qc']['components']['26']['A']['voxels'] - 1),
            m['qc']['components']['26']['A']['main'].__setitem__('voxels', m['qc']['components']['26']['A']['main']['voxels'] - 1),
            m['qc']['components']['26']['B'].__setitem__('voxels', m['qc']['components']['26']['B']['voxels'] + 1),
            m['qc']['components']['26']['B']['main'].__setitem__('voxels', m['qc']['components']['26']['B']['main']['voxels'] + 1),
        )),
    ):
        with pytest.raises(ValueError):
            verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / tag, mutate_mapping=mut_fn))

    # P2 #6: Non-ASCII / underscore float literals (0.0_0, fullwidth digits) & non-ASCII flow literals rejected!
    for bad_lit_tag, bad_lit in (('underscore', '0.0_0'), ('fullwidth', '０.０')):
        def _mut_lit(d: Path, _lit=bad_lit):
            lines = (d / 'phase_y.csv').read_text(encoding='utf-8').splitlines()
            parts = lines[0].split(',')
            parts[0] = _lit
            lines[0] = ','.join(parts)
            (d / 'phase_y.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match='non-ASCII or malformed'):
            verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / f'p2_6_{bad_lit_tag}', mutate_file=_mut_lit))

    for bad_flow_tag, bad_flow in (('flow_fw', '１'), ('flow_under', '0_1'), ('flow_ws', ' 1 ')):
        def _mut_flow(d: Path, _fl=bad_flow):
            lines = (d / 'ports.csv').read_text(encoding='utf-8').splitlines()
            parts = lines[1].split(',')
            parts[3] = _fl
            lines[1] = ','.join(parts)
            (d / 'ports.csv').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        with pytest.raises(ValueError, match='invalid ASCII flow literal'):
            verify_sealed_v2_bundle(_write_sealed_bundle(tmp_path / f'r6_p2_{bad_flow_tag}', mutate_file=_mut_flow))

    # P2 #4: Duplicate input name, wrong file binding, or negative mesh_tol_mm in receipt inputs.json MUST FAIL!
    orig_in = json.loads(Path(rg['inputs_json']).read_text(encoding='utf-8'))
    for bad_in_tag, mut_in in (
        ('dup_gmax', lambda doc: doc['inputs'].insert(0, {'name': 'Gmax', 'type': 'real', 'value': 99.0})),
        ('wrong_file', lambda doc: next(x for x in doc['inputs'] if x['name'] == 'phase_x_csv').__setitem__('value', '{{INPUT_DIR}}/phase_z.csv')),
        ('neg_mtol', lambda doc: next(x for x in doc['inputs'] if x['name'] == 'mesh_tol_mm').__setitem__('value', -1.0)),
    ):
        d_copy = json.loads(json.dumps(orig_in))
        mut_in(d_copy)
        in_p = tmp_path / f'{bad_in_tag}_in.json'
        in_bytes = json.dumps(d_copy).encode('utf-8')
        in_p.write_bytes(in_bytes)
        r_copy = dict(rg, inputs_json=str(in_p), inputs_sha256=hashlib.sha256(in_bytes).hexdigest())
        r_p = tmp_path / f'{bad_in_tag}_rec.json'
        r_p.write_text(json.dumps(r_copy), encoding='utf-8')
        with monkeypatch.context() as mp:
            mp.setattr(mod, '_http_request', lambda *a, **k: (_ for _ in ()).throw(AssertionError('HTTP must not be called')))
            with pytest.raises(SystemExit):
                mod.main(['submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456', '--receipt', str(r_p)])


def test_ntop662_native_output_json_ntop_only_stages_and_single_file_download(tmp_path: Path, monkeypatch):
    from engineering.scripts import ntop_remote as mod

    # 1) Native nTop 6.6.2 top-level list output.json (3-volume phase & 5-volume shell) passes validation and extracts volumes!
    native_phase_out = [
        {
            'name': 'Volumes_mm3',
            'type': 'list<real>',
            'components': [],
            'value': {
                'dim': {},
                'value': [
                    {'isFinite': True, 'units': {}, 'val': 4691.506463175965},
                    {'isFinite': True, 'units': {}, 'val': 11488.791224612378},
                    {'isFinite': True, 'units': {}, 'val': 11465.965115268422},
                ],
                'version': [1, 0, 0],
            },
        }
    ]
    native_shell_out = [
        {
            'name': 'Volumes_mm3',
            'type': 'list<real>',
            'components': [],
            'value': {
                'dim': {},
                'value': [
                    {'isFinite': True, 'units': {}, 'val': 4691.506},
                    {'isFinite': True, 'units': {}, 'val': 12133.538},
                    {'isFinite': True, 'units': {}, 'val': 12124.709},
                    {'isFinite': True, 'units': {}, 'val': 12926.934},
                    {'isFinite': True, 'units': {}, 'val': 37178.999},
                ],
                'version': [1, 0, 0],
            },
        }
    ]

    entries_p = mod._extract_output_entries(native_phase_out)
    mod._validate_output_json_value(entries_p[0]['value'], 'outputs[0]')
    vols_p = mod._extract_ntop_volumes_mm3(entries_p)
    assert vols_p is not None and len(vols_p) == 3 and abs(sum(vols_p) - 27646.2628) < 1e-3

    # Corrupt native nTop 6.6.2 payloads (isFinite=False, all-zero wrapped list, empty list, invalid units) MUST FAIL!
    for bad_out in (
        [],
        [{'name': 'Volumes_mm3', 'value': {'dim': {}, 'version': [1, 0, 0], 'value': [{'isFinite': False, 'units': {}, 'val': 10.0}]}}],
        [{'name': 'Volumes_mm3', 'value': {'dim': {}, 'version': [1, 0, 0], 'value': [{'isFinite': True, 'units': {}, 'val': 0.0}]}}],
        [{'name': 'Volumes_mm3', 'value': {'dim': {}, 'version': [1, 0, 0], 'value': [{'isFinite': True, 'units': 'mm3', 'val': 10.0}]}}],
    ):
        with pytest.raises(RuntimeError):
            ents = mod._extract_output_entries(bad_out)
            for idx, item in enumerate(ents):
                mod._validate_output_json_value(item['value'], f'outputs[{idx}]')

    # 2) phase_ntop (16 inputs) & shell_ntop (25 inputs): prepare -> receipt-bound submit with save_notebook=True!
    bdir = _write_sealed_bundle(tmp_path / 'bundle_ntop_only')
    tpl_sha = 'c' * 64
    for stage_name, tpl_name, exp_inputs in (
        ('phase_ntop', 'tpms_phase_gyroid_ntop.ntop', 16),
        ('shell_ntop', 'tpms_shelled_gyroid_ntop.ntop', 25),
    ):
        schema_inputs = []
        for nm in sorted(mod._EXACT_INPUTS_BY_STAGE[stage_name]):
            if nm in mod._FILE_PATH_KEYS:
                schema_inputs.append({'name': nm, 'type': 'file_path', 'value': ''})
            elif nm in mod._LENGTH_SCALAR_KEYS:
                schema_inputs.append({'name': nm, 'type': 'real', 'units': 'mm', 'value': 1.0})
            elif nm in mod._POINT_KEYS:
                schema_inputs.append({'name': nm, 'type': 'point', 'units': 'mm', 'value': [0.0, 0.0, 0.0]})
            else:
                schema_inputs.append({'name': nm, 'type': 'real', 'value': 0.0})
        schema_p = tmp_path / f'{stage_name}_schema.json'
        schema_p.write_text(json.dumps({
            'exit_code': 0,
            'template': tpl_name,
            'template_sha256': tpl_sha,
            'input_template': {'title': stage_name, 'inputs': schema_inputs},
        }), encoding='utf-8')
        rec = prepare_remote_job(
            bundle_dir=bdir,
            stage=stage_name,
            run_dir=tmp_path / f'run_{stage_name}',
            schema_file=schema_p,
        )
        assert rec['save_notebook'] is True
        assert rec['mesh_tol_mm'] is None
        assert rec['required_outputs'] == ['probe_values.csv', tpl_name]
        in_doc = json.loads(Path(rec['inputs_json']).read_text(encoding='utf-8'))
        assert len(in_doc['inputs']) == exp_inputs
        assert all(x['name'] not in ('output_stl', 'mesh_tol_mm') for x in in_doc['inputs'])

        seen_headers: dict[str, str] = {}
        out_payload = native_shell_out if stage_name == 'shell_ntop' else native_phase_out

        def _fake_http(url, *, method='GET', headers=None, _tpl=tpl_name, _out=out_payload, **kwargs):
            if method == 'POST' and url.endswith('/v1/jobs'):
                seen_headers.update(headers or {})
                return 202, json.dumps({'job_id': 'job1', 'state': 'queued'}).encode('utf-8')
            if url.endswith('/v1/jobs/job1/files/output.json'):
                return 200, json.dumps(_out).encode('utf-8')
            assert url.endswith('/v1/jobs/job1')
            return 200, json.dumps({
                'job_id': 'job1',
                'state': 'completed',
                'exit_code': 0,
                'template': _tpl,
                'template_sha256': tpl_sha,
                'output_json': _out,
                'output_files': [
                    _output_entry(_out),
                    {'name': 'probe_values.csv', 'bytes': 3407, 'sha256': 'd' * 64},
                    {'name': _tpl, 'bytes': 8870725, 'sha256': 'e' * 64},
                ],
                'artifact_ready': True,
            }).encode('utf-8')

        with monkeypatch.context() as mp:
            mp.setattr(mod, '_http_request', _fake_http)
            mp.setattr(mod.time, 'sleep', lambda _s: None)
            rc = mod.main([
                'submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456',
                '--receipt', str(tmp_path / f'run_{stage_name}' / 'build_receipt.json'),
            ])
            assert rc == 0
            assert seen_headers.get('X-TM1-Save-Notebook') == 'true'

    # 3) Single-file download endpoint GET /v1/jobs/<id>/files/<filename> + fetch-file CLI + traversal rejection!
    tpl_dir = tmp_path / 'srv_tpl'
    work_dir = tmp_path / 'srv_work'
    tpl_dir.mkdir()
    (tpl_dir / 'tpms_phase_gyroid_ntop.ntop').write_bytes(b'NTOP-HEADER')

    fake_ntop = tmp_path / 'fake_ntopcl_singlefile.py'
    fake_ntop.write_text(
        'import json, sys\n'
        'from pathlib import Path\n'
        'args = sys.argv[1:]\n'
        'if "-V" in args or "--version" in args:\n'
        '    print("nTop 6.6.2"); sys.exit(0)\n'
        'out_j = Path(args[args.index("-o") + 1])\n'
        'if "-s" in args: Path(args[-1]).write_bytes(b"rebuilt")\n'
        'out_j.parent.mkdir(parents=True, exist_ok=True)\n'
        'out_j.write_text(json.dumps([{"name":"Volumes_mm3","type":"list<real>","value":{"dim":{},"version":[1,0,0],"value":[{"isFinite":True,"units":{},"val":100.0}]}}]), encoding="utf-8")\n'
        '(out_j.parent / "probe_values.csv").write_text("1,2,3\\n", encoding="utf-8")\n',
        encoding='utf-8',
    )
    rt = BridgeRuntime(
        ntopcl_exe=sys.executable,
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token='secret_tok_9876543210',
        extra_ntop_args=[str(fake_ntop)],
    )
    srv = _BridgeHTTPServer(('127.0.0.1', 0), rt)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        res = submit_remote_build(
            f'http://127.0.0.1:{port}',
            token='secret_tok_9876543210',
            template='tpms_phase_gyroid_ntop.ntop',
            inputs_payload={'inputs': []},
            save_notebook=True,
            poll_interval_s=0.05,
            required_outputs=['probe_values.csv', 'tpms_phase_gyroid_ntop.ntop'],
            require_output_json=True,
        )
        assert res['state'] == 'completed'
        assert res['volumes_mm3'] == [100.0]
        dst = tmp_path / 'dl_probe.csv'
        rc_f = mod.main([
            'fetch-file', '--server', f'http://127.0.0.1:{port}', '--token', 'secret_tok_9876543210',
            '--job-id', res['job_id'], '--file', 'probe_values.csv', '--out', str(dst),
        ])
        assert rc_f == 0
        assert dst.read_text(encoding='utf-8') == '1,2,3\n'
        with pytest.raises(ValueError, match='Invalid remote output filename'):
            mod.fetch_remote_output_file(
                f'http://127.0.0.1:{port}', token='secret_tok_9876543210',
                job_id=res['job_id'], filename='../input.json', dest_path=tmp_path / 'bad.txt',
            )
    finally:
        srv.shutdown()
        srv.server_close()
        rt.close()

    # 4) Verify shell eta_mm consistency between prepare and submit when mesh_tol_mm = 0.025 (eta_mm = 0.05)!
    sh_schema_inputs = []
    for nm in sorted(mod._EXACT_INPUTS_BY_STAGE['shell']):
        if nm in mod._FILE_PATH_KEYS:
            sh_schema_inputs.append({'name': nm, 'type': 'file_path', 'value': ''})
        elif nm in mod._LENGTH_SCALAR_KEYS:
            sh_schema_inputs.append({'name': nm, 'type': 'real', 'units': 'mm', 'value': 1.0})
        elif nm in mod._POINT_KEYS:
            sh_schema_inputs.append({'name': nm, 'type': 'point', 'units': 'mm', 'value': [0.0, 0.0, 0.0]})
        else:
            sh_schema_inputs.append({'name': nm, 'type': 'real', 'value': 0.0})
    sh_schema_p = tmp_path / 'shell_025_schema.json'
    sh_schema_p.write_text(json.dumps({
        'exit_code': 0,
        'template': 'tpms_shelled_gyroid.ntop',
        'template_sha256': tpl_sha,
        'input_template': {'title': 'shell', 'inputs': sh_schema_inputs},
    }), encoding='utf-8')
    rec_025 = prepare_remote_job(
        bundle_dir=bdir, stage='shell', run_dir=tmp_path / 'run_shell_025',
        mesh_tol_mm=0.025, t_shell_mm=1.5, schema_file=sh_schema_p,
    )
    assert rec_025['eta_mm'] == 0.05

    def _shell_http(url, *, method='GET', **kwargs):
        if method == 'POST':
            return 202, json.dumps({'job_id': 'j25', 'state': 'queued'}).encode('utf-8')
        if url.endswith('/v1/jobs/j25/files/output.json'):
            return 200, json.dumps(native_shell_out).encode('utf-8')
        assert url.endswith('/v1/jobs/j25')
        return 200, json.dumps({
            'job_id': 'j25', 'state': 'completed', 'exit_code': 0, 'template': 'tpms_shelled_gyroid.ntop',
            'template_sha256': tpl_sha, 'output_json': native_shell_out,
            'output_files': [
                _output_entry(native_shell_out),
                {'name': 'FinalBody.stl', 'bytes': 1234, 'sha256': 'a' * 64},
                {'name': 'probe_values.csv', 'bytes': 3407, 'sha256': 'b' * 64},
            ],
            'artifact_ready': True,
        }).encode('utf-8')

    with monkeypatch.context() as mp:
        mp.setattr(mod, '_http_request', _shell_http)
        mp.setattr(mod.time, 'sleep', lambda _s: None)
        assert mod.main([
            'submit', '--server', 'http://127.0.0.1:1', '--token', 'tok123456',
            '--receipt', str(tmp_path / 'run_shell_025' / 'build_receipt.json'),
        ]) == 0


def test_ignore_proxy_deny_redirect_and_bound_reply(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append(self.path)
            code = {'/redirect': 307, '/denied': 403, '/revoked': 401}.get(self.path, 200)
            self.send_response(code)
            self.send_header('Location', '/unexpected')
            self.end_headers()
            self.wfile.write(self.headers.get('Authorization', '').encode() + b' ' * 1000)

    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        token = 'test-redirect-sentinel'
        with pytest.raises(ValueError, match='untrusted_transport'):
            _http_request(url + '/redirect', token=token)
        assert requests == ['/redirect']
        for path, code in [('/revoked', 401), ('/denied', 403)]:
            assert _http_request(url + path, token=token) == (code, b'')
        with pytest.raises(ValueError, match='Oversized'):
            _http_request(url + '/large', token=token, limit=512)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_bad_zip_members(tmp_path):
    from engineering.scripts.ntop_remote import _extract_zip_safely

    for idx, name in enumerate(('CON.txt', 'a:stream', '/abs', 'a\\foo', 'a/foo', 'name.', 'extra ', 'A.CSV', 'link')):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('a.csv', b'a')
            info = zipfile.ZipInfo(name)
            if name == 'link':
                info.external_attr = 0o120777 << 16
            archive.writestr(info, b'x')
        with pytest.raises(ValueError):
            _extract_zip_safely(buf.getvalue(), tmp_path / str(idx), max_uncompressed_bytes=100)


def test_bridge_nonblocking_health_warm_schema_cold_503_and_invalidation(tmp_path: Path, monkeypatch):
    import uuid
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    work_dir = tmp_path / 'work'
    tpl_dir.mkdir()
    work_dir.mkdir()
    tpl_a = tpl_dir / 'warm_a.ntop'
    tpl_b = tpl_dir / 'cold_b.ntop'
    tpl_a.write_bytes(b'template-a-v1')
    tpl_b.write_bytes(b'template-b-v1')
    sha_a1 = hashlib.sha256(b'template-a-v1').hexdigest()
    sha_b1 = hashlib.sha256(b'template-b-v1').hexdigest()

    fake_script = tmp_path / 'fake_engine.py'
    fake_script.write_text('# mock v1\n', encoding='utf-8')
    token = 'c-cache-token-123456'

    counts = {'version': 0, 'schema': 0, 'build': 0}
    count_lock = threading.Lock()
    build_entered = threading.Event()
    build_release = threading.Event()
    schema_entered = threading.Event()
    schema_release = threading.Event()
    gate_schema = {'active': False, 'fail_once': False, 'mutate_tpl': None}

    def fake_run(argv, cwd, *, timeout_s=10, cancel=None):
        args = [str(a) for a in argv]
        if '--version' in args:
            with count_lock:
                counts['version'] += 1
            return 0, b'nTop 6.6.2\n', b''
        if '-t' in args:
            with count_lock:
                counts['schema'] += 1
            if gate_schema['fail_once']:
                gate_schema['fail_once'] = False
                return 3, b'', b'transient failure'
            if gate_schema['mutate_tpl'] is not None:
                target_p, new_bytes = gate_schema['mutate_tpl']
                gate_schema['mutate_tpl'] = None
                target_p.write_bytes(new_bytes)
            if gate_schema['active']:
                schema_entered.set()
                assert schema_release.wait(timeout=10)
            (Path(cwd) / 'input_template.json').write_text(json.dumps({'inputs': [{'name': 'implicit_csv'}]}), encoding='utf-8')
            (Path(cwd) / 'output_template.json').write_text(json.dumps({'outputs': []}), encoding='utf-8')
            return 0, b'', b''
        with count_lock:
            counts['build'] += 1
        build_entered.set()
        assert build_release.wait(timeout=10)
        out_path = Path(args[args.index('-o') + 1])
        out_path.write_text(json.dumps({'outputs': []}), encoding='utf-8')
        Path(args[-1]).write_bytes(b'built-model-bytes')
        return 0, b'', b''

    monkeypatch.setattr(bridge, '_run_process', fake_run)
    runtime = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=[str(fake_script)],
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token=token,
    )
    server = bridge._BridgeHTTPServer(('127.0.0.1', 0), runtime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{server.server_port}'

    def raw_get(path: str, *, auth: bool = True) -> tuple[int, dict[str, str], bytes]:
        headers = {'Authorization': f'Bearer {token}'} if auth else {}
        req = Request(base + path, headers=headers)
        try:
            resp = opener.open(req, timeout=5)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    try:
        # 1. Startup warmed version exactly once; repeated /health does not spawn --version.
        assert counts['version'] == 1
        st, _, body = raw_get('/health', auth=False)
        assert st == 200
        h0 = json.loads(body)
        assert h0['ntopcl_version'] == 'nTop 6.6.2' and h0['busy'] is False and h0['queue_depth'] == 0
        assert h0['templates_count'] == 2
        assert counts['version'] == 1

        # 2. Warm warm_a.ntop schema once; second request hits cache (no extra -t call).
        st, _, body = raw_get('/v1/templates/warm_a.ntop/schema')
        assert st == 200 and json.loads(body)['template_sha256'] == sha_a1
        assert counts['schema'] == 1
        st, _, body = raw_get('/v1/templates/warm_a.ntop/schema')
        assert st == 200 and json.loads(body)['template_sha256'] == sha_a1
        assert counts['schema'] == 1

        # 3. While an active build holds _ntop_lock: /health, /v1/templates, and warm schema all succeed;
        #    cold schema returns fast 503 + Retry-After: 1 + error="busy" without invoking -t.
        rec = runtime.submit_job(
            template_name='warm_a.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=sha_a1,
        )
        assert build_entered.wait(timeout=5)
        st, _, body = raw_get('/health', auth=False)
        assert st == 200
        h_busy = json.loads(body)
        assert h_busy['busy'] is True and h_busy['jobs']['running'] == 1 and h_busy['queue_depth'] == 0
        assert counts['version'] == 1

        st, _, body = raw_get('/v1/templates')
        assert st == 200 and len(json.loads(body)['templates']) == 2

        st, _, body = raw_get('/v1/templates/warm_a.ntop/schema')
        assert st == 200 and json.loads(body)['template_sha256'] == sha_a1
        assert counts['schema'] == 1

        st, hdrs, body = raw_get('/v1/templates/cold_b.ntop/schema')
        assert st == 503
        assert hdrs.get('Retry-After') == '1'
        assert json.loads(body) == {'protocol': bridge.PROTOCOL_VERSION, 'error': 'busy'}
        assert counts['schema'] == 1

        # Client remote_json maps schema 503 -> ValueError('engine_unavailable'),
        # while non-schema 503 stays RuntimeError('remote_unreachable').
        with monkeypatch.context() as mp:
            mp.setattr(bridge, 'validate_origin', lambda origin, **kw: origin.rstrip('/'))
            with pytest.raises(ValueError, match='engine_unavailable'):
                bridge.remote_json(base, '/v1/templates/cold_b.ntop/schema', token=token)
            mp.setattr(bridge, '_http_request', lambda *a, **kw: (503, b''))
            with pytest.raises(RuntimeError, match='remote_unreachable'):
                bridge.remote_json(base, '/v1/templates', token=token)

        build_release.set()
        deadline = time.monotonic() + 5
        while runtime.get_job(rec.job_id).state != 'completed':
            assert time.monotonic() < deadline
            time.sleep(0.02)

        # 4. Concurrent cold schema requests invoke at most ONE -t probe; second gets 503.
        gate_schema['active'] = True
        results: list[int] = []

        def worker_call():
            s, _, _ = raw_get('/v1/templates/cold_b.ntop/schema')
            results.append(s)

        t1 = threading.Thread(target=worker_call)
        t1.start()
        assert schema_entered.wait(timeout=5)
        st2, hdrs2, _ = raw_get('/v1/templates/cold_b.ntop/schema')
        assert st2 == 503 and hdrs2.get('Retry-After') == '1'
        schema_release.set()
        t1.join(timeout=5)
        gate_schema['active'] = False
        assert results == [200]
        assert counts['schema'] == 2
        st_hit, _, body_hit = raw_get('/v1/templates/cold_b.ntop/schema')
        assert st_hit == 200 and json.loads(body_hit)['template_sha256'] == sha_b1
        assert counts['schema'] == 2

        # 5. Same-size + preserved-mtime overwrite invalidates warm cache immediately.
        st_before = tpl_a.stat()
        tpl_a.write_bytes(b'template-a-v2')
        os.utime(tpl_a, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        sha_a2 = hashlib.sha256(b'template-a-v2').hexdigest()
        assert sha_a2 != sha_a1
        st, _, body = raw_get('/v1/templates/warm_a.ntop/schema')
        assert st == 200 and json.loads(body)['template_sha256'] == sha_a2
        assert counts['schema'] == 3

        # 6. /health completes even when _lock is held inside a paused _persist call.
        persist_entered = threading.Event()
        persist_release = threading.Event()
        orig_persist = runtime._persist

        def paused_persist(job_rec, *, create=False):
            persist_entered.set()
            assert persist_release.wait(timeout=5)
            return orig_persist(job_rec, create=create)

        monkeypatch.setattr(runtime, '_persist', paused_persist)
        t_pers = threading.Thread(
            target=lambda: runtime.lookup_request(str(uuid.uuid4()), cancel=True)
        )
        t_pers.start()
        assert persist_entered.wait(timeout=5)
        st, _, body = raw_get('/health', auth=False)
        assert st == 200 and json.loads(body)['status'] == 'ok'
        persist_release.set()
        t_pers.join(timeout=5)
        monkeypatch.setattr(runtime, '_persist', orig_persist)

        # 6b. Returned cached dict is a fresh copy; mutating it must not corrupt the cache.
        c1 = runtime.inspect_template_schema('warm_a.ntop')
        c1['input_template']['inputs'].append({'name': 'mutated'})
        c2 = runtime.inspect_template_schema('warm_a.ntop')
        assert len(c2['input_template']['inputs']) == 1
        assert counts['schema'] == 3

        # 6c. Non-zero exit_code is not cached, and mid-probe file replacement must not return 200.
        tpl_c = tpl_dir / 'transient_c.ntop'
        tpl_c.write_bytes(b'template-c-v1')
        gate_schema['fail_once'] = True
        st, _, body = raw_get('/v1/templates/transient_c.ntop/schema')
        assert st == 200 and json.loads(body)['exit_code'] == 3
        assert counts['schema'] == 4
        # Overwriting template during -t probe must reject (non-200) and not poison cache.
        gate_schema['mutate_tpl'] = (tpl_c, b'template-c-v2')
        st, _, _ = raw_get('/v1/templates/transient_c.ntop/schema')
        assert st == 404
        assert counts['schema'] == 5
        sha_c2 = hashlib.sha256(b'template-c-v2').hexdigest()
        st, _, body = raw_get('/v1/templates/transient_c.ntop/schema')
        assert st == 200 and json.loads(body)['template_sha256'] == sha_c2
        assert counts['schema'] == 6

        # 7. Replacing the engine script invalidates version & schema cache and rejects new probes.
        fake_script.write_text('# mock v2 replaced\n', encoding='utf-8')
        st, _, _ = raw_get('/v1/templates/warm_a.ntop/schema')
        assert st == 500
        st, _, body = raw_get('/health', auth=False)
        assert st == 200 and json.loads(body)['ntopcl_version'] == 'unavailable'
    finally:
        build_release.set()
        schema_release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        runtime.close()


def _write_tag_helper(path: Path, tag: str, *, flag_file: Path | None = None, exec_log: Path | None = None) -> None:
    lines = [
        'import json, sys',
        'from pathlib import Path',
        'args = sys.argv[1:]',
    ]
    if flag_file is not None:
        lines.extend([
            'if "--version" in args:',
            f'    if not Path({str(flag_file)!r}).is_file():',
            '        sys.exit(1)',
            '    print("nTop 6.6.2")',
            '    sys.exit(0)',
        ])
    else:
        lines.extend([
            'if "--version" in args:',
            '    print("nTop 6.6.2")',
            '    sys.exit(0)',
        ])
    lines.extend([
        'if "-t" in args:',
        f'    Path("input_template.json").write_text(json.dumps({{"inputs": [{{"name": {tag!r}}}]}}), encoding="utf-8")',
        '    Path("output_template.json").write_text(json.dumps({"outputs": []}), encoding="utf-8")',
        '    sys.exit(0)',
    ])
    if exec_log is not None:
        lines.append(f'with Path({str(exec_log)!r}).open("a", encoding="utf-8") as f: f.write({(tag + chr(10))!r})')
    lines.extend([
        'out_j = Path(args[args.index("-o") + 1])',
        'out_j.parent.mkdir(parents=True, exist_ok=True)',
        f'out_j.write_text(json.dumps({{"engine": {tag!r}}}), encoding="utf-8")',
        'if "-s" in args:',
        f'    Path(args[-1]).write_bytes({("built-" + tag).encode("ascii")!r})',
        'sys.exit(0)',
    ])
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def test_c01_hardlinked_engine_cannot_pin_cache_or_execute(tmp_path: Path, monkeypatch):
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    work_dir = tmp_path / 'work'
    tpl_dir.mkdir()
    tpl = tpl_dir / 't.ntop'
    tpl.write_bytes(b'tpl-v1')
    tpl_sha = hashlib.sha256(b'tpl-v1').hexdigest()

    helper = tmp_path / 'helper_hl.py'
    exec_log = tmp_path / 'exec.log'
    _write_tag_helper(helper, 'A', exec_log=exec_log)
    alias = tmp_path / 'helper_hl_alias.py'
    os.link(helper, alias)
    assert helper.stat().st_nlink == 2

    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token='c01-token-123456',
    )
    try:
        assert rt.health()['ntopcl_version'] == 'unavailable'
        assert rt._pinned_engine_identity is None
        assert rt._engine_generation == 0
        with pytest.raises(bridge.EngineUnavailable):
            rt.inspect_template_schema('t.ntop')
        with pytest.raises(bridge.EngineUnavailable):
            rt.submit_job(
                template_name='t.ntop',
                inputs_payload={'inputs': []},
                bundle_zip_bytes=b'',
                save_notebook=True,
                build_artifact=False,
                expected_template_sha256=tpl_sha,
            )
        # Same-length + preserved-mtime rewrite still cannot bypass unverifiable identity.
        st0 = helper.stat()
        _write_tag_helper(helper, 'B', exec_log=exec_log)
        os.utime(helper, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        with pytest.raises(bridge.EngineUnavailable):
            rt.inspect_template_schema('t.ntop')
        with pytest.raises(bridge.EngineUnavailable):
            rt.submit_job(
                template_name='t.ntop',
                inputs_payload={'inputs': []},
                bundle_zip_bytes=b'',
                save_notebook=True,
                build_artifact=False,
                expected_template_sha256=tpl_sha,
            )
        assert not exec_log.exists()
    finally:
        rt.close()

    # Single-link helper with non-file flags (-I, -B) pins cleanly and catches same-mtime rewrite.
    clean_helper = tmp_path / 'helper_clean.py'
    _write_tag_helper(clean_helper, 'A')
    rt2 = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(clean_helper)],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work2',
        token='c01-token-123456',
    )
    try:
        assert rt2.health()['ntopcl_version'] == 'nTop 6.6.2'
        assert rt2._engine_generation == 1
        sc = rt2.inspect_template_schema('t.ntop')
        assert sc['input_template']['inputs'][0]['name'] == 'A'
        st1 = clean_helper.stat()
        _write_tag_helper(clean_helper, 'B')
        assert clean_helper.stat().st_size == st1.st_size
        os.utime(clean_helper, ns=(st1.st_atime_ns, st1.st_mtime_ns))
        with pytest.raises(RuntimeError, match='engine_replaced'):
            rt2.inspect_template_schema('t.ntop')
    finally:
        rt2.close()

    # Engine with no file-type extra args still pins cleanly.
    monkeypatch.setattr(bridge, '_run_process', lambda *a, **kw: (0, b'nTop 6.6.2\n', b''))
    rt3 = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B'],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work3',
        token='c01-token-123456',
    )
    try:
        assert rt3.health()['ntopcl_version'] == 'nTop 6.6.2'
        assert rt3._engine_generation == 1
    finally:
        rt3.close()


def test_c02_warmup_failure_blocks_jobs_and_recovers_via_authenticated_health(tmp_path: Path, monkeypatch):
    import uuid
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    work_dir = tmp_path / 'work'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-c02')
    tpl_sha = hashlib.sha256(b'tpl-c02').hexdigest()

    flag_file = tmp_path / 'ready.flag'
    exec_log = tmp_path / 'exec_c02.log'
    helper = tmp_path / 'helper_c02.py'
    _write_tag_helper(helper, 'A', flag_file=flag_file, exec_log=exec_log)
    token = 'c02-token-123456'

    version_calls = {'n': 0}
    orig_engine_version = bridge.engine_version

    def _counting_version(*args, **kwargs):
        version_calls['n'] += 1
        return orig_engine_version(*args, **kwargs)

    monkeypatch.setattr(bridge, 'engine_version', _counting_version)
    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token=token,
    )
    srv = bridge._BridgeHTTPServer(('127.0.0.1', 0), rt)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{srv.server_port}'

    def _req(path: str, *, method: str = 'GET', auth: bool = True, data: bytes | None = None, headers: dict | None = None):
        hdrs = dict(headers or {})
        if auth:
            hdrs['Authorization'] = f'Bearer {token}'
        req = Request(base + path, data=data, headers=hdrs, method=method)
        try:
            resp = opener.open(req, timeout=10)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    try:
        assert version_calls['n'] == 1
        # Anonymous /health never spawns --version.
        st, h_anon = _req('/health', auth=False)
        assert st == 200 and h_anon['ntopcl_version'] == 'unavailable'
        assert version_calls['n'] == 1

        # Direct submit while unverified returns 503 engine_unavailable with 0 executions.
        post_body = json.dumps({
            'template': 't.ntop', 'inputs': {'inputs': []},
            'save_notebook': True, 'build_artifact': False, 'expected_template_sha256': tpl_sha,
        }).encode('utf-8')
        st, err_doc = _req(
            '/v1/jobs', method='POST', data=post_body,
            headers={'Content-Type': 'application/json', 'Content-Length': str(len(post_body))},
        )
        assert st == 503 and err_doc['error'] == 'engine_unavailable'
        assert not exec_log.exists()

        # First authenticated /health attempts recovery once while still broken; rapid second is rate-limited.
        st, h_fail1 = _req('/health', auth=True)
        assert st == 200 and h_fail1['ntopcl_version'] == 'unavailable'
        assert version_calls['n'] == 2
        st, h_fail2 = _req('/health', auth=True)
        assert st == 200 and h_fail2['ntopcl_version'] == 'unavailable'
        assert version_calls['n'] == 2

        # Once engine recovers and backoff elapses, authenticated /health recovers cleanly.
        flag_file.write_text('ok', encoding='utf-8')
        with rt._schema_lock:
            rt._next_warmup_at = 0.0
        st, h_ok = _req('/health', auth=True)
        assert st == 200 and h_ok['ntopcl_version'] == 'nTop 6.6.2'
        assert version_calls['n'] == 3
        assert rt._engine_generation == 1

        # Schema & durable job now succeed.
        st, sc = _req('/v1/templates/t.ntop/schema', auth=True)
        assert st == 200 and sc['input_template']['inputs'][0]['name'] == 'A'

        req_id = str(uuid.uuid4())
        st, job = _req(
            '/v1/jobs', method='POST', data=post_body,
            headers={
                'Content-Type': 'application/json',
                'Content-Length': str(len(post_body)),
                'X-TM1-Request-Id': req_id,
            },
        )
        assert st == 202
        deadline = time.monotonic() + 10
        while rt.get_job(job['job_id']).state != 'completed':
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert exec_log.read_text(encoding='utf-8').splitlines() == ['A']

        # Invalidate engine after pinning: authenticated /health must NOT silently recover a replaced engine,
        # new request_id is rejected with 503, and same request_id replay still returns the original record.
        _write_tag_helper(helper, 'B', flag_file=flag_file, exec_log=exec_log)
        st, _ = _req('/v1/templates/t.ntop/schema', auth=True)
        assert st == 500
        st, h_inv = _req('/health', auth=True)
        assert st == 200 and h_inv['ntopcl_version'] == 'unavailable'

        st, replay = _req(
            '/v1/jobs', method='POST', data=post_body,
            headers={
                'Content-Type': 'application/json',
                'Content-Length': str(len(post_body)),
                'X-TM1-Request-Id': req_id,
            },
        )
        assert st == 202 and replay['job_id'] == job['job_id']

        st, rejected = _req(
            '/v1/jobs', method='POST', data=post_body,
            headers={
                'Content-Type': 'application/json',
                'Content-Length': str(len(post_body)),
                'X-TM1-Request-Id': str(uuid.uuid4()),
            },
        )
        assert st == 503 and rejected['error'] == 'engine_unavailable'
        assert exec_log.read_text(encoding='utf-8').splitlines() == ['A']
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
        rt.close()


def test_c03_engine_pin_blocks_mid_execution_replacement_and_never_publishes_b(tmp_path: Path, monkeypatch):
    import uuid
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-c03')
    tpl_sha = hashlib.sha256(b'tpl-c03').hexdigest()

    helper = tmp_path / 'helper_c03.py'
    exec_log = tmp_path / 'exec_c03.log'
    _write_tag_helper(helper, 'A', exec_log=exec_log)

    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work1',
        token='c03-token-123456',
    )
    try:
        assert rt.health()['ntopcl_version'] == 'nTop 6.6.2'
        # Subtest 1 (Windows read-lock pinning): attempting overwrite or os.replace after snapshot_template fails with PermissionError.
        if sys.platform == 'win32':
            orig_snap = bridge.snapshot_template
            lock_results: list[str] = []

            def _attack_after_snapshot(source, target, **kw):
                digest = orig_snap(source, target, **kw)
                if Path(target).name == 't.ntop':
                    try:
                        helper.write_text('# replaced\n', encoding='utf-8')
                        lock_results.append('write_succeeded')
                    except PermissionError:
                        lock_results.append('write_blocked')
                    tmp_b = tmp_path / 'replacement_b.py'
                    _write_tag_helper(tmp_b, 'B', exec_log=exec_log)
                    try:
                        os.replace(tmp_b, helper)
                        lock_results.append('replace_succeeded')
                    except PermissionError:
                        lock_results.append('replace_blocked')
                return digest

            monkeypatch.setattr(bridge, 'snapshot_template', _attack_after_snapshot)
            rec = rt.submit_job(
                template_name='t.ntop',
                inputs_payload={'inputs': []},
                bundle_zip_bytes=b'',
                save_notebook=True,
                build_artifact=False,
                expected_template_sha256=tpl_sha,
            )
            deadline = time.monotonic() + 10
            while rt.get_job(rec.job_id).state not in ('completed', 'failed'):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            monkeypatch.setattr(bridge, 'snapshot_template', orig_snap)
            assert lock_results == ['write_blocked', 'replace_blocked']
            assert rec.output_json == {'engine': 'A'}
            assert exec_log.read_text(encoding='utf-8').splitlines() == ['A']

        # Subtest 2 (after_launch detects replacement if file was swapped during run): output B is NEVER published.
        recheck_calls = {'n': 0}
        orig_recheck = rt._recheck_pinned_engine

        def _fail_after_launch(gen, eid):
            recheck_calls['n'] += 1
            if recheck_calls['n'] == 2:
                rt._invalidate_engine()
                raise RuntimeError('engine_replaced')
            return orig_recheck(gen, eid)

        monkeypatch.setattr(rt, '_recheck_pinned_engine', _fail_after_launch)
        req_id = str(uuid.uuid4())
        rec2 = rt.submit_job(
            template_name='t.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=tpl_sha,
            request_id=req_id,
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec2.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec2.state == 'failed'
        assert rec2.output_files == []
        assert rec2.output_json is None
        assert rt.health()['ntopcl_version'] == 'unavailable'
        # Durable request preserves the failed record and never re-submits.
        looked = rt.lookup_request(req_id)
        assert looked is not None and looked.job_id == rec2.job_id and looked.state == 'failed'
    finally:
        rt.close()


def test_c04_c05_c06_cancel_persist_error_bad_schema_and_close_probe_cancellation(tmp_path: Path, monkeypatch):
    import uuid
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    tpl_a = tpl_dir / 'a.ntop'
    tpl_b = tpl_dir / 'b.ntop'
    tpl_a.write_bytes(b'tpl-a-1')
    tpl_b.write_bytes(b'tpl-b-1')
    sha_a = hashlib.sha256(b'tpl-a-1').hexdigest()

    fake_script = tmp_path / 'fake_c456.py'
    fake_script.write_text('# c456\n', encoding='utf-8')

    mode = {'schema': 'ok', 'mutate_on_fail': False, 'block_probe': False}
    probe_entered = threading.Event()
    schema_calls = {'n': 0}

    def _fake_run(argv, cwd, *, timeout_s=10, cancel=None):
        args = [str(a) for a in argv]
        if '--version' in args:
            return 0, b'nTop 6.6.2\n', b''
        if '-t' in args:
            schema_calls['n'] += 1
            if mode['block_probe']:
                probe_entered.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if cancel and cancel():
                        raise bridge.Cancelled('cancelled')
                    time.sleep(0.01)
            if mode['mutate_on_fail']:
                tpl_b.write_bytes(b'tpl-b-mutated')
                return 3, b'', b'fail'
            if mode['schema'] == 'bad_scalar':
                (Path(cwd) / 'input_template.json').write_text('42', encoding='utf-8')
                (Path(cwd) / 'output_template.json').write_text('"bad"', encoding='utf-8')
                return 0, b'', b''
            if mode['schema'] == 'bad_outputs':
                (Path(cwd) / 'input_template.json').write_text(json.dumps({'inputs': [{'name': 'x'}]}), encoding='utf-8')
                (Path(cwd) / 'output_template.json').write_text(json.dumps({'outputs': 'not-a-list'}), encoding='utf-8')
                return 0, b'', b''
            (Path(cwd) / 'input_template.json').write_text(json.dumps({'inputs': [{'name': 'x'}]}), encoding='utf-8')
            (Path(cwd) / 'output_template.json').write_text(json.dumps({'outputs': []}), encoding='utf-8')
            return 0, b'', b''
        return 0, b'', b''

    monkeypatch.setattr(bridge, '_run_process', _fake_run)
    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=[str(fake_script)],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work',
        token='c456-token-123456',
    )
    try:
        # C-04: Queued cancel hitting _persist OSError must still sync health and allow cold schema probe.
        exec_entered = threading.Event()
        exec_release = threading.Event()
        orig_exec = rt._execute_job

        def _paused_exec(jid):
            exec_entered.set()
            assert exec_release.wait(timeout=5)
            return orig_exec(jid)

        monkeypatch.setattr(rt, '_execute_job', _paused_exec)
        req_id = str(uuid.uuid4())
        rec = rt.submit_job(
            template_name='a.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=sha_a,
            request_id=req_id,
        )
        assert exec_entered.wait(timeout=5)
        orig_persist = rt._persist
        monkeypatch.setattr(rt, '_persist', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))
        with pytest.raises(OSError, match='disk full'):
            rt.cancel_job(rec.job_id)
        monkeypatch.setattr(rt, '_persist', orig_persist)
        exec_release.set()
        time.sleep(0.05)
        monkeypatch.setattr(rt, '_execute_job', orig_exec)

        h = rt.health()
        assert h['jobs']['queued'] == 0 and h['queue_depth'] == 0 and h['busy'] is False
        # Cold schema probe on b.ntop must succeed immediately (no spurious SchemaBusy).
        sc_ok = rt.inspect_template_schema('b.ntop')
        assert sc_ok['exit_code'] == 0 and schema_calls['n'] == 1

        # C-05: Malformed JSON schemas must fail and NEVER enter cache; subsequent valid schema succeeds.
        mode['schema'] = 'bad_scalar'
        with pytest.raises(RuntimeError, match='output_invalid'):
            rt.inspect_template_schema('a.ntop')
        mode['schema'] = 'bad_outputs'
        with pytest.raises(RuntimeError, match='output_invalid'):
            rt.inspect_template_schema('a.ntop')
        mode['schema'] = 'ok'
        sc_a = rt.inspect_template_schema('a.ntop')
        assert sc_a['input_template']['inputs'] == [{'name': 'x'}]
        assert schema_calls['n'] == 4

        # C-05 combo: non-zero exit_code + mid-probe template change raises template_mismatch instead of returning exit_code=3.
        tpl_b.write_bytes(b'tpl-b-2')
        mode['mutate_on_fail'] = True
        with pytest.raises(ValueError, match='template_mismatch'):
            rt.inspect_template_schema('b.ntop')
        mode['mutate_on_fail'] = False

        # C-06: close() cancels in-flight schema probe, waits for exit, and leaves cache empty & busy=False.
        tpl_b.write_bytes(b'tpl-b-3')
        mode['block_probe'] = True
        probe_exc: list[BaseException] = []

        def _probe_worker():
            try:
                rt.inspect_template_schema('b.ntop')
            except BaseException as exc:  # noqa: BLE001
                probe_exc.append(exc)

        t_probe = threading.Thread(target=_probe_worker)
        t_probe.start()
        assert probe_entered.wait(timeout=5)
        rt.close()
        t_probe.join(timeout=2)
        assert not t_probe.is_alive()
        assert probe_exc and isinstance(probe_exc[0], bridge.Cancelled)
        assert rt.health()['busy'] is False
        assert len(rt._schema_cache) == 0
        with pytest.raises(RuntimeError, match='runtime_closed'):
            rt.inspect_template_schema('a.ntop')
    finally:
        rt.close()


def _relink_dir(link: Path, target: Path) -> None:
    import subprocess

    if link.exists() or link.is_symlink():
        if sys.platform == 'win32':
            subprocess.run(['cmd', '/c', 'rmdir', str(link)], check=True, capture_output=True, text=True)
        else:
            link.unlink()
    if sys.platform == 'win32':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], check=True, capture_output=True, text=True)
    else:
        link.symlink_to(target)


def test_r2_c03a_c03b_pinned_launch_path_and_strict_artifact_delivery(tmp_path: Path, monkeypatch):
    import uuid
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-r2-c03')
    tpl_sha = hashlib.sha256(b'tpl-r2-c03').hexdigest()

    dir_a = tmp_path / 'dir_a'
    dir_b = tmp_path / 'dir_b'
    dir_a.mkdir()
    dir_b.mkdir()
    exec_log = tmp_path / 'exec_r2.log'
    _write_tag_helper(dir_a / 'helper.py', 'A', exec_log=exec_log)
    _write_tag_helper(dir_b / 'helper.py', 'B', exec_log=exec_log)
    current = tmp_path / 'current'
    _relink_dir(current, dir_a)
    token = 'r2-c03-token-123456'

    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(current / 'helper.py')],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work',
        token=token,
    )
    srv = bridge._BridgeHTTPServer(('127.0.0.1', 0), rt)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{srv.server_port}'

    def _raw_get(path: str) -> tuple[int, bytes]:
        req = Request(base + path, headers={'Authorization': f'Bearer {token}'})
        try:
            resp = opener.open(req, timeout=10)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, resp.read()

    try:
        assert rt.health()['ntopcl_version'] == 'nTop 6.6.2'
        # 1) R2-C-03a flip-and-restore between before_launch and process spawn:
        #    pinned canonical path executes A (never B!), and B never impersonates A.
        orig_run = bridge._run_process
        seen_argvs: list[list[str]] = []

        def _flip_and_restore(argv, cwd, **kw):
            seen_argvs.append([str(x) for x in argv])
            _relink_dir(current, dir_b)
            try:
                return orig_run(argv, cwd, **kw)
            finally:
                _relink_dir(current, dir_a)

        monkeypatch.setattr(bridge, '_run_process', _flip_and_restore)
        rec1 = rt.submit_job(
            template_name='t.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=tpl_sha,
            request_id=str(uuid.uuid4()),
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec1.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec1.state == 'completed'
        assert rec1.output_json == {'engine': 'A'}
        assert exec_log.read_text(encoding='utf-8').splitlines() == ['A']
        assert str(dir_a.resolve()) in seen_argvs[-1][3]
        # Completed on-demand /artifact serves ONLY verified manifest files (ignores rogue disk files).
        (rec1.job_dir / 'outputs' / 'rogue.txt').write_text('rogue', encoding='utf-8')
        st_art, z_bytes = _raw_get(f'/v1/jobs/{rec1.job_id}/artifact')
        assert st_art == 200
        with zipfile.ZipFile(io.BytesIO(z_bytes), 'r') as zf:
            names = set(zf.namelist())
            assert 'output.json' in names and 't.ntop' in names and 'rogue.txt' not in names

        # 2) R2-C-03a + R2-C-03b flip-and-keep: B still never launches, after_launch fails the job,
        #    and BOTH /files/* and /artifact return 404 (never leaking rejected outputs!).
        def _flip_and_keep(argv, cwd, **kw):
            _relink_dir(current, dir_b)
            return orig_run(argv, cwd, **kw)

        monkeypatch.setattr(bridge, '_run_process', _flip_and_keep)
        rec2 = rt.submit_job(
            template_name='t.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=tpl_sha,
            request_id=str(uuid.uuid4()),
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec2.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        monkeypatch.setattr(bridge, '_run_process', orig_run)
        assert rec2.state == 'failed'
        assert rec2.output_files == []
        assert rec2.public_view()['artifact_ready'] is False
        assert exec_log.read_text(encoding='utf-8').splitlines() == ['A', 'A']
        assert _raw_get(f'/v1/jobs/{rec2.job_id}/files/output.json')[0] == 404
        assert _raw_get(f'/v1/jobs/{rec2.job_id}/files/t.ntop')[0] == 404
        assert _raw_get(f'/v1/jobs/{rec2.job_id}/artifact')[0] == 404
        assert rt.health()['ntopcl_version'] == 'unavailable'
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
        rt.close()


def test_r2_c01_relative_extra_arg_frozen_to_launch_cwd(tmp_path: Path, monkeypatch):
    from tm1.applications.ntop import bridge

    root = tmp_path / 'rel_root'
    launch_dir = root / 'launch'
    work_dir = root / 'run'
    tpl_dir = root / 'templates'
    for d in (launch_dir, work_dir, tpl_dir):
        d.mkdir(parents=True)
    (tpl_dir / 't.ntop').write_bytes(b'tpl-rel')
    tpl_sha = hashlib.sha256(b'tpl-rel').hexdigest()

    tool_parent = root / 'tool.py'
    tool_work = work_dir / 'tool.py'
    _write_tag_helper(tool_parent, 'A')
    _write_tag_helper(tool_work, 'A')

    monkeypatch.chdir(launch_dir)
    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', '../tool.py'],
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token='r2-c01-token-123456',
    )
    try:
        assert rt.health()['ntopcl_version'] == 'nTop 6.6.2'
        # Overwriting root/run/tool.py to B (same size/mtime) must NOT affect execution because root/tool.py is bound.
        st0 = tool_work.stat()
        _write_tag_helper(tool_work, 'B')
        os.utime(tool_work, ns=(st0.st_atime_ns, st0.st_mtime_ns))

        sc = rt.inspect_template_schema('t.ntop')
        assert sc['input_template']['inputs'][0]['name'] == 'A'
        rec = rt.submit_job(
            template_name='t.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=False,
            expected_template_sha256=tpl_sha,
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec.state == 'completed' and rec.output_json == {'engine': 'A'}

        # Overwriting the bound root/tool.py to B immediately invalidates.
        st1 = tool_parent.stat()
        _write_tag_helper(tool_parent, 'B')
        os.utime(tool_parent, ns=(st1.st_atime_ns, st1.st_mtime_ns))
        with pytest.raises(RuntimeError, match='engine_replaced'):
            rt.inspect_template_schema('t.ntop')
    finally:
        rt.close()


def test_r2_c02_schema_shares_recovery_backoff_and_returns_busy_during_recovery(tmp_path: Path, monkeypatch):
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-r2-c02')
    helper = tmp_path / 'helper_c02_r2.py'
    helper.write_text('# stub\n', encoding='utf-8')
    token = 'r2-c02-token-123456'

    calls = {'version': 0}
    block_recovery = {'active': False}
    recovery_entered = threading.Event()
    recovery_release = threading.Event()

    def _fake_version(*args, **kwargs):
        calls['version'] += 1
        if block_recovery['active']:
            recovery_entered.set()
            assert recovery_release.wait(timeout=5)
        return 'unavailable'

    monkeypatch.setattr(bridge, 'engine_version', _fake_version)
    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work',
        token=token,
    )
    srv = bridge._BridgeHTTPServer(('127.0.0.1', 0), rt)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{srv.server_port}'

    def _get(path: str, *, auth: bool = True) -> tuple[int, dict[str, str], dict]:
        hdrs = {'Authorization': f'Bearer {token}'} if auth else {}
        req = Request(base + path, headers=hdrs)
        try:
            resp = opener.open(req, timeout=10)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode('utf-8'))

    try:
        assert calls['version'] == 1
        # Anonymous health never spawns version.
        st, _, _ = _get('/health', auth=False)
        assert st == 200 and calls['version'] == 1
        # First authenticated health tries once -> 2 calls, sets backoff.
        st, _, _ = _get('/health', auth=True)
        assert st == 200 and calls['version'] == 2
        # Rapid second auth health AND three rapid schema requests must ALL honor backoff (still 2 calls!).
        st, _, _ = _get('/health', auth=True)
        assert st == 200 and calls['version'] == 2
        for _ in range(3):
            st, _, doc = _get('/v1/templates/t.ntop/schema', auth=True)
            assert st == 503 and doc['error'] == 'engine_unavailable'
        assert calls['version'] == 2

        # When auth /health is actively running a recovery probe, concurrent cold schema returns 503 busy + Retry-After: 1!
        with rt._schema_lock:
            rt._next_warmup_at = 0.0
        block_recovery['active'] = True
        t_rec = threading.Thread(target=lambda: _get('/health', auth=True))
        t_rec.start()
        assert recovery_entered.wait(timeout=5)
        st_b, hdrs_b, doc_b = _get('/v1/templates/t.ntop/schema', auth=True)
        assert st_b == 503
        assert hdrs_b.get('Retry-After') == '1'
        assert doc_b == {'protocol': bridge.PROTOCOL_VERSION, 'error': 'busy'}
        recovery_release.set()
        t_rec.join(timeout=5)
        assert calls['version'] == 3
    finally:
        recovery_release.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
        rt.close()


def test_r3_c03b_download_integrity_prebuilt_tamper_and_missing_cache_recovery(tmp_path: Path, monkeypatch):
    import uuid
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-r3-c03b')
    tpl_sha = hashlib.sha256(b'tpl-r3-c03b').hexdigest()

    helper = tmp_path / 'helper_r3.py'
    _write_tag_helper(helper, 'A')
    token = 'r3-c03b-token-123456'

    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=tmp_path / 'work',
        token=token,
    )
    srv = bridge._BridgeHTTPServer(('127.0.0.1', 0), rt)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{srv.server_port}'

    def _raw_get(path: str) -> tuple[int, bytes]:
        req = Request(base + path, headers={'Authorization': f'Bearer {token}'})
        try:
            resp = opener.open(req, timeout=10)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, resp.read()

    try:
        # 1) Completed job with prebuilt artifact.zip (build_artifact=True)
        rec = rt.submit_job(
            template_name='t.ntop',
            inputs_payload={'inputs': []},
            bundle_zip_bytes=b'',
            save_notebook=True,
            build_artifact=True,
            expected_template_sha256=tpl_sha,
            request_id=str(uuid.uuid4()),
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec.state == 'completed' and rec.artifact_zip is not None and rec.artifact_zip.is_file()
        orig_zip_bytes = rec.artifact_zip.read_bytes()

        # Baseline downloads succeed and match manifest.
        st_f, body_f = _raw_get(f'/v1/jobs/{rec.job_id}/files/output.json')
        assert st_f == 200 and json.loads(body_f) == {'engine': 'A'}
        dl_ok = bridge.fetch_remote_output_file(
            base, token=token, job_id=rec.job_id, filename='output.json', dest_path=tmp_path / 'dl_ok.json'
        )
        assert json.loads(dl_ok.read_text(encoding='utf-8')) == {'engine': 'A'}

        # R3-C-03b-2: Removing prebuilt artifact.zip must NOT break GET /v1/jobs/<id> or GET /artifact!
        saved_zip = rec.job_dir / 'artifact.zip.bak'
        rec.artifact_zip.rename(saved_zip)
        st_j, body_j = _raw_get(f'/v1/jobs/{rec.job_id}')
        assert st_j == 200
        jdoc = json.loads(body_j)
        assert jdoc['state'] == 'completed' and jdoc['artifact_ready'] is True and jdoc['artifact_bytes'] == 0
        st_rebuild, rebuilt_zip = _raw_get(f'/v1/jobs/{rec.job_id}/artifact')
        assert st_rebuild == 200
        with zipfile.ZipFile(io.BytesIO(rebuilt_zip), 'r') as zf:
            assert json.loads(zf.read('output.json')) == {'engine': 'A'}

        # R3-C-03b-1 (B): Tampering prebuilt artifact.zip (same member names, same size, B content) MUST return 404!
        tampered_buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(orig_zip_bytes), 'r') as zin, zipfile.ZipFile(
            tampered_buf, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as zout:
            for info in zin.infolist():
                payload = zin.read(info)
                if info.filename == 'output.json':
                    payload = payload.replace(b'"A"', b'"B"')
                zout.writestr(info.filename, payload)
        rec.artifact_zip.write_bytes(tampered_buf.getvalue())
        assert _raw_get(f'/v1/jobs/{rec.job_id}/artifact')[0] == 404

        # Restore intact prebuilt artifact.zip -> serves verified A bytes again.
        rec.artifact_zip.write_bytes(orig_zip_bytes)
        st_restored, restored_zip = _raw_get(f'/v1/jobs/{rec.job_id}/artifact')
        assert st_restored == 200
        with zipfile.ZipFile(io.BytesIO(restored_zip), 'r') as zf:
            assert json.loads(zf.read('output.json')) == {'engine': 'A'}

        # R3-C-03b-1 (A): Same-length disk overwrite of outputs/output.json ("A" -> "B") MUST fail /files/* with 404
        # AND fetch_remote_output_file must fail without writing B to target!
        out_json = rec.job_dir / 'outputs' / 'output.json'
        orig_out = out_json.read_bytes()
        tampered_out = orig_out.replace(b'"A"', b'"B"')
        assert len(tampered_out) == len(orig_out)
        out_json.write_bytes(tampered_out)
        assert _raw_get(f'/v1/jobs/{rec.job_id}/files/output.json')[0] == 404
        bad_dest = tmp_path / 'must_not_exist.json'
        with pytest.raises(RuntimeError):
            bridge.fetch_remote_output_file(
                base, token=token, job_id=rec.job_id, filename='output.json', dest_path=bad_dest
            )
        assert not bad_dest.exists()

        # If prebuilt cache is ALSO gone while outputs/output.json is tampered -> rebuild fails closed with 404!
        rec.artifact_zip.unlink()
        assert _raw_get(f'/v1/jobs/{rec.job_id}/artifact')[0] == 404

        # Client-side defense-in-depth: even if a rogue server returned tampered ZIP bytes for submit_remote_build,
        # _verify_artifact_zip_against_manifest rejects it BEFORE writing to output_dir.
        with pytest.raises(RuntimeError, match='manifest|disagrees'):
            bridge._verify_artifact_zip_against_manifest(tampered_buf.getvalue(), jdoc)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
        rt.close()


def test_r4_c01_to_c05_type_strict_json_cache_status_large_inline_manifest_and_zip_bounds(
    tmp_path: Path, monkeypatch
):
    import ctypes
    import uuid
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from tm1.applications.ntop import bridge

    # 1) R4-C-01: Type-strict JSON comparison (1.00 vs true MUST fail!) + single-source manifest->inline binding + restart recovery!
    oj_num = b'{"outputs":[{"name":"Volumes_mm3","value":[1.00,2,3]}]}'
    oj_bool = b'{"outputs":[{"name":"Volumes_mm3","value":[true,2,3]}]}'
    assert len(oj_num) == len(oj_bool) == 55
    buf_bool = io.BytesIO()
    with zipfile.ZipFile(buf_bool, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr('output.json', oj_bool)
    fake_job_bool = {
        'job_id': '20261230T000000Z-12345678',
        'state': 'completed',
        'exit_code': 0,
        'output_json': json.loads(oj_num),
        'output_files': [{'name': 'output.json', 'bytes': len(oj_bool), 'sha256': hashlib.sha256(oj_bool).hexdigest()}],
    }
    with pytest.raises(RuntimeError, match='disagrees with inline'):
        bridge._verify_artifact_zip_against_manifest(buf_bool.getvalue(), fake_job_bool, require_output_json=True)

    # Server-side: mutating output.json between collect_manifest and _open_verified_output_file fails the job cleanly
    # (never publishing mismatched inline vs manifest), and restart recovery refuses tampered output.json on disk!
    tpl_dir = tmp_path / 'templates'
    tpl_dir.mkdir()
    (tpl_dir / 't.ntop').write_bytes(b'tpl-r4')
    tpl_sha = hashlib.sha256(b'tpl-r4').hexdigest()
    helper = tmp_path / 'helper_r4.py'
    mode_file = tmp_path / 'mode.txt'
    mode_file.write_text('volumes', encoding='utf-8')
    helper.write_text(
        'import json, sys\n'
        'from pathlib import Path\n'
        'args = sys.argv[1:]\n'
        'if "--version" in args:\n'
        '    print("nTop 6.6.2"); sys.exit(0)\n'
        'if "-t" in args:\n'
        '    Path("input_template.json").write_text(json.dumps({"inputs":[{"name":"x"}]}), encoding="utf-8")\n'
        '    Path("output_template.json").write_text(json.dumps({"outputs":[]}), encoding="utf-8")\n'
        '    sys.exit(0)\n'
        'out_j = Path(args[args.index("-o") + 1])\n'
        'out_j.parent.mkdir(parents=True, exist_ok=True)\n'
        f'mode = Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()\n'
        'if mode == "large_compact":\n'
        '    out_j.write_bytes(b"{\\"series\\":[" + b",".join([b"1"]*200000) + b"]}")\n'
        'else:\n'
        f'    out_j.write_bytes({oj_num!r})\n'
        'if "-s" in args: Path(args[-1]).write_bytes(b"new-notebook-A")\n',
        encoding='utf-8',
    )
    token = 'r4-token-123456'
    work_dir = tmp_path / 'work'
    rt = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        extra_ntop_args=['-I', '-B', str(helper)],
        templates_dir=tpl_dir,
        work_dir=work_dir,
        token=token,
    )
    srv = bridge._BridgeHTTPServer(('127.0.0.1', 0), rt)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    opener = build_opener(ProxyHandler({}))
    base = f'http://127.0.0.1:{srv.server_port}'

    def _raw_get(path: str) -> tuple[int, bytes]:
        req = Request(base + path, headers={'Authorization': f'Bearer {token}'})
        try:
            resp = opener.open(req, timeout=10)
        except HTTPError as exc:
            resp = exc
        with resp:
            return resp.status, resp.read()

    try:
        # 1b) Mutating output.json to [true,2,3] right AFTER collect_manifest fails job (no inconsistent completion).
        orig_collect = bridge.collect_manifest
        mutated_once = {'done': False}

        def _mutate_after_collect(directory):
            manifest = orig_collect(directory)
            if Path(directory).name == 'outputs' and not mutated_once['done']:
                mutated_once['done'] = True
                (Path(directory) / 'output.json').write_bytes(oj_bool)
            return manifest

        monkeypatch.setattr(bridge, 'collect_manifest', _mutate_after_collect)
        rec_race = rt.submit_job(
            template_name='t.ntop', inputs_payload={'inputs': []}, bundle_zip_bytes=b'',
            save_notebook=True, build_artifact=True, expected_template_sha256=tpl_sha,
            request_id=str(uuid.uuid4()),
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec_race.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        monkeypatch.setattr(bridge, 'collect_manifest', orig_collect)
        assert rec_race.state == 'failed' and rec_race.output_files == [] and rec_race.output_json is None

        # 2) Normal completed job with durable request_id + prebuilt artifact.zip for R4-C-02 & restart recovery.
        req_id = str(uuid.uuid4())
        rec_ok = rt.submit_job(
            template_name='t.ntop', inputs_payload={'inputs': []}, bundle_zip_bytes=b'',
            save_notebook=True, build_artifact=True, expected_template_sha256=tpl_sha,
            request_id=req_id,
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec_ok.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec_ok.state == 'completed' and rec_ok.artifact_zip is not None

        # R4-C-02a: Exclusive Windows handle on prebuilt artifact.zip -> status reports artifact_bytes=0,
        # while /artifact rebuilds from verified outputs -> 200.
        if sys.platform == 'win32':
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.CreateFileW.restype = ctypes.c_void_p
            k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            excl = k32.CreateFileW(str(rec_ok.artifact_zip), 0x80000000, 0, None, 3, 0, None)
            assert excl and excl != ctypes.c_void_p(-1).value
            try:
                st_j, body_j = _raw_get(f'/v1/jobs/{rec_ok.job_id}')
                assert st_j == 200 and json.loads(body_j)['artifact_bytes'] == 0
                st_a, _ = _raw_get(f'/v1/jobs/{rec_ok.job_id}/artifact')
                assert st_a == 200
            finally:
                k32.CloseHandle(excl)

        # R4-C-02b: Replacing prebuilt artifact.zip with an empty directory -> status reports 0, /artifact returns 404!
        bak_zip = rec_ok.job_dir / 'artifact.zip.saved'
        rec_ok.artifact_zip.rename(bak_zip)
        rec_ok.artifact_zip.mkdir()
        st_j, body_j = _raw_get(f'/v1/jobs/{rec_ok.job_id}')
        assert st_j == 200 and json.loads(body_j)['artifact_bytes'] == 0
        assert _raw_get(f'/v1/jobs/{rec_ok.job_id}/artifact')[0] == 404
        rec_ok.artifact_zip.rmdir()
        bak_zip.rename(rec_ok.artifact_zip)

        # R4-C-03: 400 KB compact output.json stays well under 2 MiB status limit so fetch_remote_output_file succeeds!
        mode_file.write_text('large_compact', encoding='utf-8')
        rec_big = rt.submit_job(
            template_name='t.ntop', inputs_payload={'inputs': []}, bundle_zip_bytes=b'',
            save_notebook=True, build_artifact=False, expected_template_sha256=tpl_sha,
        )
        deadline = time.monotonic() + 10
        while rt.get_job(rec_big.job_id).state not in ('completed', 'failed'):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert rec_big.state == 'completed'
        dl_small = bridge.fetch_remote_output_file(
            base, token=token, job_id=rec_big.job_id, filename='t.ntop', dest_path=tmp_path / 'small_t.ntop'
        )
        assert dl_small.read_bytes() == b'new-notebook-A'

        # R4-C-01 restart recovery: tamper outputs/output.json on disk, start fresh BridgeRuntime on same work_dir,
        # lookup_request preserves request identity and sets output_json=None (never serves tampered 2.00!).
        (rec_ok.job_dir / 'outputs' / 'output.json').write_bytes(oj_num.replace(b'1.00', b'2.00'))
        rt_restart = bridge.BridgeRuntime(
            ntopcl_exe=sys.executable,
            extra_ntop_args=['-I', '-B', str(helper)],
            templates_dir=tpl_dir,
            work_dir=work_dir,
            token=token,
        )
        try:
            recovered = rt_restart.lookup_request(req_id)
            assert recovered is not None and recovered.job_id == rec_ok.job_id
            assert recovered.output_json is None
        finally:
            rt_restart.close()

        # R4-C-04: Abnormal exit_code (7, False, None) and duplicate manifest entries rejected by BOTH client validators!
        base_job = {
            'job_id': rec_ok.job_id, 'state': 'completed', 'exit_code': 0,
            'output_files': [{'name': 't.ntop', 'bytes': 14, 'sha256': hashlib.sha256(b'new-notebook-A').hexdigest()}],
        }
        for bad_exit in (7, False, None):
            with pytest.raises(RuntimeError, match='invalid exit_code'):
                bridge._validated_client_manifest({**base_job, 'exit_code': bad_exit})
        dup_job = {
            **base_job,
            'output_files': [
                base_job['output_files'][0],
                {'name': 't.ntop', 'bytes': 14, 'sha256': '0' * 64},
            ],
        }
        with pytest.raises(RuntimeError, match='Duplicate'):
            bridge._validated_client_manifest(dup_job)

        # R4-C-05: Pre-check rejects oversized ZIP entry BEFORE calling archive.open()!
        big_member = b'Z' * 8192
        z_big = io.BytesIO()
        with zipfile.ZipFile(z_big, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('big.bin', big_member)
        job_big = {
            'job_id': '20261230T000000Z-abcdef01', 'state': 'completed', 'exit_code': 0,
            'output_files': [{'name': 'big.bin', 'bytes': len(big_member), 'sha256': hashlib.sha256(big_member).hexdigest()}],
        }
        opened = {'count': 0}
        orig_open = zipfile.ZipFile.open

        def _spy_open(self, *a, **kw):
            opened['count'] += 1
            return orig_open(self, *a, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(bridge, 'DEFAULT_MAX_UPLOAD_BYTES', 4096)
            mp.setattr(zipfile.ZipFile, 'open', _spy_open)
            with pytest.raises(ValueError, match='Invalid ZIP entry'):
                bridge._verify_artifact_zip_against_manifest(z_big.getvalue(), job_big, max_uncompressed_bytes=4096)
        assert opened['count'] == 0
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
        rt.close()
