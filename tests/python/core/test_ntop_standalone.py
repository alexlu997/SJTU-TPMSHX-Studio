"""Run the one-file service without site packages, a project checkout or native modules."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

import pytest

from engineering.scripts import generate_ntop_remote as generator
from tm1.applications.ntop import bridge


def test_generator_rejects_drift(tmp_path, monkeypatch):
    script = generator.TARGET.read_bytes()
    assert script == generator.HEADER + generator.SOURCE.read_bytes() and b'\r' not in script
    monkeypatch.setattr(generator, 'TARGET', tmp_path / 'ntop_remote.py')
    generator.main([])
    assert generator.TARGET.read_bytes() == script
    generator.TARGET.write_bytes(script + b' ')
    with pytest.raises(SystemExit, match='differs at byte'):
        generator.main(['--check'])


_MOCK = r"""
import json, os, sys, time
from pathlib import Path
assert 'TM1_NTOP_TOKEN' not in os.environ
args = sys.argv[1:]
if '--version' in args:
    print('nTop 6.6.2')
elif '-t' in args:
    Path('input_template.json').write_bytes(b'{"inputs":[]}')
    Path('output_template.json').write_bytes(b'{"outputs":[]}')
else:
    job = json.loads(Path(args[args.index('-j') + 1]).read_bytes())
    if job.get('slow'):
        time.sleep(30)
    Path(args[args.index('-o') + 1]).write_bytes(b'{"outputs":[]}')
    Path(args[-1]).write_bytes(b'new model')
"""

# Inject only the mock executable, a shutdown signal and the isolated interpreter flags.
_HARNESS = r"""
import runpy, sys, threading
assert not any('site-packages' in x or x.endswith('src') for x in sys.path)
ns = runpy.run_path('ntop_remote.py', run_name='standalone')
scope = ns['main'].__globals__
original = scope['_run_process']
def run(argv, *args, **kw):
    return original([sys.executable, '-I', '-S', '-B', '-c', MOCK, *argv[1:]], *args, **kw)
scope['_run_process'] = run
server = scope['_BridgeHTTPServer']
class Stoppable(server):
    def serve_forever(self):
        def shutdown():
            sys.stdin.readline()
            self.shutdown()
        threading.Thread(target=shutdown, daemon=True).start()
        super().serve_forever()
scope['_BridgeHTTPServer'] = Stoppable
raise SystemExit(ns['main'](['serve', '--port', '0', '--ntopcl', sys.executable, *sys.argv[1:]]))
"""


@contextmanager
def _isolated(directory, token):
    parent = directory.parent
    env = {**os.environ, 'TM1_NTOP_TOKEN': token, 'HTTP_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': ''}
    proc = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', f'MOCK={_MOCK!r}\n' + _HARNESS,
                             '--templates-dir', parent / 'templates', '--work-dir', parent / 'jobs'],
                            cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline()
        assert 'listening on port' in line, line
        origin = f'http://127.0.0.1:{int(line.split()[-1])}'
        opener = build_opener(ProxyHandler({}))

        def call(path, payload=None, request_id=None, status=200):
            headers = {'Authorization': 'Bearer ' + token}
            if request_id:
                headers['X-TM1-Request-Id'] = request_id
            request = Request(origin + path, headers=headers, data=None if payload is None else json.dumps(payload).encode())
            try:
                reply = opener.open(request, timeout=10)
            except HTTPError as exc:
                reply = exc
            with reply:
                raw = reply.read()
                assert reply.status == status, raw
                assert token.encode() not in raw
                return raw if '/files/' in path else json.loads(raw)

        yield call
    finally:
        try:
            stdout, stderr = proc.communicate('\n', timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        assert token not in stdout + stderr + line and proc.returncode == 0, stderr


def test_isolated_serve_replay_cancel_and_fetch(tmp_path):
    deployment = tmp_path / 'empty'
    deployment.mkdir()
    target = deployment / 'ntop_remote.py'
    shutil.copyfile(generator.TARGET, target)
    assert list(deployment.iterdir()) == [target]
    help_text = subprocess.check_output([sys.executable, '-I', '-S', '-B', 'ntop_remote.py', '--help'],
                                        cwd=deployment, timeout=15)
    assert b'serve' in help_text and b'prepare' in help_text
    templates = tmp_path / 'templates'
    templates.mkdir()
    name = 'mock.ntop'
    (templates / name).write_bytes(b'template')
    digest = hashlib.sha256(b'template').hexdigest()
    request_id = str(uuid.uuid4())
    token = 'isolation-' + uuid.uuid4().hex
    data = dict(template=name, expected_template_sha256=digest, save_notebook=True,
                build_artifact=False, inputs={'inputs': []})

    def wait(call, job_id, expected):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            row = call('/v1/jobs/' + job_id)
            if row['state'] == expected:
                return row
            time.sleep(.05)
        pytest.fail(f'Expected {expected}, got {row["state"]}')

    with _isolated(deployment, token) as call:
        health = call('/health')
        assert health['ntopcl_version'] == 'nTop 6.6.2' and 'request_lookup_v1' in health['capabilities']
        assert call('/v1/templates')['templates'][0]['sha256'] == digest
        assert call(f'/v1/templates/{name}/schema')['template_sha256'] == digest
        row = call('/v1/jobs', data, request_id, 202)
        job = row['job_id']
        assert call('/v1/jobs', data, request_id, 202)['job_id'] == job
        assert call('/v1/requests/' + request_id)['manifest_digest'] == row['manifest_digest']
        call('/v1/jobs', dict(data, save_notebook=False), request_id, 409)
        wait(call, job, 'completed')
        assert call(f'/v1/jobs/{job}/files/{name}') == b'new model'
        req2 = str(uuid.uuid4())
        slow = dict(data, inputs={'inputs': [], 'slow': True})
        job2 = call('/v1/jobs', slow, req2, 202)['job_id']
        wait(call, job2, 'running')
        queued = call('/v1/jobs', slow, str(uuid.uuid4()), 202)['job_id']
        assert call(f'/v1/jobs/{queued}/cancel', {})['state'] == 'cancelled'
        call(f'/v1/jobs/{job2}/cancel', {})
        wait(call, job2, 'cancelled')
        tombstone = str(uuid.uuid4())
        assert call(f'/v1/requests/{tombstone}/cancel', {})['state'] == 'cancelled'
        call('/v1/jobs', data, tombstone, 409)
    with _isolated(deployment, token) as call:
        assert call('/v1/requests/' + request_id)['job_id'] == job
        assert call('/v1/jobs', data, request_id, 202)['state'] == 'completed'
        assert call(f'/v1/jobs/{job}/files/{name}') == b'new model'
        call('/v1/jobs', data, tombstone, 409)
    assert list(deployment.iterdir()) == [target]
    assert len(list((tmp_path / 'jobs').glob('job-*'))) == 3
    assert all(token.encode() not in p.read_bytes() for p in tmp_path.rglob('*') if p.is_file())


def test_bounded_child_output_and_process_tree(tmp_path, monkeypatch):
    monkeypatch.setenv('TM1_NTOP_TOKEN', 'must-not-inherit')
    code, out, err = bridge._run_process(
        [sys.executable, '-I', '-B', '-S', '-c',
         'import os,sys;assert "TM1_NTOP_TOKEN" not in os.environ;'
         'sys.stdout.write("x"*250000);sys.stderr.write("y"*250000)'],
        tmp_path, timeout_s=10)
    assert code == 0 and out == b'x' * 65536 and err == b'y' * 65536
    child = "from pathlib import Path;import time,os;Path('child').write_text(str(os.getpid()));time.sleep(30)"
    parent = (f'import subprocess,sys,time;subprocess.Popen([sys.executable,"-I","-S","-B","-c",{child!r}]);'
              'time.sleep(30)')
    marker = tmp_path / 'child'
    with pytest.raises(bridge.Cancelled):
        bridge._run_process([sys.executable, '-I', '-S', '-B', '-c', parent], tmp_path,
                            timeout_s=10, cancel=lambda: marker.is_file() and marker.stat().st_size > 0)
    pid = int(marker.read_text(encoding='utf-8'))
    if sys.platform == 'win32':
        import ctypes as ct

        kernel = ct.WinDLL('kernel32')
        kernel.OpenProcess.restype = ct.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(ct.c_void_p(handle), 0) == 0
            finally:
                kernel.CloseHandle(ct.c_void_p(handle))
    elif Path('/proc').is_dir():
        status = Path(f'/proc/{pid}/stat')
        assert not status.exists() or status.read_text().split()[2] == 'Z'


def test_unchanged_notebook_is_not_success(tmp_path, monkeypatch):
    (tmp_path / 'outputs').mkdir()
    (tmp_path / 'input.json').write_bytes(b'{}')
    (tmp_path / 'template_snapshot.ntop').write_bytes(b'original')
    monkeypatch.setattr(bridge, '_run_process', lambda *a, **kw: (0, b'', b''))
    with pytest.raises(ValueError, match='output_invalid'):
        bridge.execute_notebook(['unused'], tmp_path, 'example.ntop', hashlib.sha256(b'original').hexdigest())


@pytest.mark.windows_only
@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file sharing and Authenticode')
def test_pin_excludes_concurrent_replacement(tmp_path, monkeypatch):
    from tm1.applications.ntop import exe_trust

    path = tmp_path / 'ntopcl.exe'
    shutil.copyfile(sys._base_executable, path)
    # The temporary folder is intentionally writable. Test handle sharing separately.
    monkeypatch.setattr(exe_trust, '_trusted_acl', lambda *a, **kw: None)
    with exe_trust._pin(path):
        with pytest.raises(PermissionError):
            path.rename(tmp_path / 'other.exe')
        with pytest.raises(PermissionError):
            path.open('r+b').close()
    path.rename(tmp_path / 'other.exe')
