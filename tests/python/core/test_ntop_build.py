"""Exercise the shared staging contract with a local process and a loopback workstation."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import sys
import threading
from urllib.parse import quote
import uuid

import pytest

from tm1.applications.ntop import bridge, build, exe_trust
from test_ntop_remote import _write_sealed_bundle


def volumes(values):
    data = [{'isFinite': True, 'units': {}, 'val': v} for v in values]
    return [{'name': 'Volumes_mm3', 'type': 'list<real>', 'components': [],
             'value': {'dim': {}, 'version': [1, 0, 0], 'value': data}}]


@pytest.mark.parametrize('wrapped', [False, True])
def test_volume_contract_and_limits(wrapped):
    def verify(values, stage='phase_ntop', dims=(10, 10, 10), s=None):
        data = volumes(values)
        return bridge.validate_volumes({'outputs': data} if wrapped else data, strict=True,
                                       stage=stage, domain_mm=dims, t_shell_mm=s)

    assert verify([100, 500, 405])['closure_rel'] == .005
    assert verify([100, 500, 395])['closure_rel'] == .005
    assert verify([100, 200, 400, 405, 1000], 'shell_ntop', (8, 8, 8), 1)['closure_rel'] == .005
    assert verify([100, 200, 400, 405, 1005], 'shell_ntop', (8, 8, 8), 1)['outer_rel'] == .005
    for bad in ([100], [1] * 5, [1] * 6, [True, 499, 500], [float('nan'), 400, 500],
                [math.inf, 400, 500], [-0.0, 500, 500], [-1.0, 500, 501], [100, 500, math.nextafter(405, math.inf)]):
        with pytest.raises(ValueError):
            verify(bad)
    for bad in ([200, 100, 400, 500, 1000], [513, 600, 200, 200, 1000], [100, 200, 400, 406, 1000],
                [100, 200, 400, 406, 1006], [100, 200, 400, 1000, 400], [1] * 6, [1] * 3):
        with pytest.raises(ValueError):
            verify(bad, 'shell_ntop', (8, 8, 8), 1)
    assert bridge.validate_volumes(volumes([100])) == {'volumes_mm3': [100.]}


def test_volume_shape_and_duplicate_keys():
    raw = json.dumps(volumes([1, 3, 4]))
    for data in (raw.replace('"name"', '"name": "bad", "name"'), raw.replace('"isFinite": true', '"isFinite": false'),
                 raw.replace('[1, 0, 0]', '[true, 0, 0]'), raw.replace('"units": {}', '"units": "m"'),
                 raw.replace('"dim": {}', '"dim": {"m": 3}'), raw.replace('"val": 1', '"val": NaN'),
                 raw.replace('"val": 1', '"val": 1e500'), raw.replace('"components": []', '"components":[false]'),
                 raw.replace('"val": 1', '"val": "1"'), raw.replace('"type":', '"log": "x", "type":'),
                 volumes([1, 3, 4]) * 2, {'outputs': volumes([1, 3, 4]), 'extra': []}):
        with pytest.raises(ValueError):
            bridge.validate_volumes(data, strict=True, stage='phase_ntop', domain_mm=[2, 2, 2])


def _schema(entry):
    stage = entry['stage']
    keys = ('phase_x_csv phase_y_csv phase_z_csv grad_phase_x_csv grad_phase_y_csv grad_phase_z_csv '
            'tfield_csv probe_in_csv probe_out_csv Lx_mm Ly_mm Lz_mm R_mm delta_levelset epsG Gmax')
    values = [4000, 11000, 12648]
    if stage == 'shell_ntop':
        keys += ' t_shell_mm Ai_lo Ai_hi Ao_lo Ao_hi Bi_lo Bi_hi Bo_lo Bo_hi'
        values = [4000, 12000, 11000, 14179, 37179]
    inputs = []
    for name in keys.split():
        kind = 'point' if name.endswith(('_lo', '_hi')) else 'file_path' if name.endswith('_csv') else 'real'
        item = dict(name=name, type=kind, description='private-directory', value='private-directory')
        if kind == 'point' or name.endswith('_mm'):
            item['units'] = 'mm'
        inputs.append(item)
    return dict(protocol=bridge.PROTOCOL_VERSION, template=entry['filename'], template_sha256=entry['sha256'],
                input_template={'inputs': inputs, 'title': 'private-directory'}, exit_code=0,
                output_template=volumes(values), log='private-directory')


def test_all_four_approved_schema_bindings():
    policy = build.load_policy()
    assert policy['ntop_versions'] == ['6.6.2'] and len(policy['templates']) == 4
    for t in policy['templates']:
        assert t['template_K'] == 4 and t['accepted_plan_K'] == [4, 8, 12]
        assert t['bytes'] > 8_000_000 and len(t['sha256']) == 64
        clean = build.bind_schema(_schema(t), t, '6.6.2')
        assert 'private-directory' not in json.dumps(clean)
        for mutate in (lambda a: a.append(a[0]), lambda a: a.reverse(), lambda a: a[0].update(units='mm'),
                       lambda a: a[-1].update(required=False), lambda a: a[1].update(unknown=1)):
            raw = _schema(t)
            mutate(raw['input_template']['inputs'])
            with pytest.raises(build.BuildError, match='schema_mismatch'):
                build.bind_schema(raw, t, '6.6.2')


_ENGINE = r"""
import json, os, sys, pathlib
from pathlib import Path

assert not any(k.upper() == 'TM1_NTOP_TOKEN' for k in os.environ)
args = sys.argv[1:]
if '--version' in args:
    print('nTop 6.6.2')
    raise SystemExit
model = Path(args[-1])
schema = json.loads(model.read_text(encoding='utf-8'))
if '-t' in args:
    for key in ('input_template', 'output_template'):
        Path(key + '.json').write_text(json.dumps(schema[key]), encoding='utf-8')
    raise SystemExit
assert args[:3] == ['-v', '2', '-j'] and args[4] == '-o' and args[6] == '-s'
inputs = json.loads(Path(args[3]).read_text(encoding='utf-8'))
values = {t['name']:t['value'] for t in inputs['inputs']}
assert values['Lx_mm'] == 48 and values['Ly_mm'] == 24
xyz = Path(values['probe_in_csv']).read_text(encoding='ascii').splitlines()
header = 'x_mm,y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid\n'
rows = ''.join(row + ',0,0,0,1,0,0,0,1,0,0,0,1,-0.2\n' for row in xyz)
Path(values['probe_out_csv']).write_bytes((header + rows).encode())
Path(args[5]).write_text(json.dumps(schema['output_template']), encoding='utf-8')
model.write_bytes(b'fresh notebook')
"""


def _uid():
    return str(uuid.uuid4())


def _case(tmp_path, monkeypatch, stage, k, implicit=False):
    count = 16 if implicit else 15

    def fields(mapping):
        mapping.update(warnings_zh=[], source={'source_sha256': 'e' * 64})
        mapping['wall'].update(wall_rule='normal_offset_v2', K=k)
        mapping['tpms'].update(phase_rule='neumann_dct1_hermite_v2')
        mapping['phase'].update(algorithm='neumann_dct1_hermite_v2')
        formula = mapping['formula']
        formula.update(version='tm1.ntop-formula/2', K=k,
                       probes=[dict(formula['probes'][0], xyz_mm=[i, 2.0, 3.0]) for i in range(count)])
        checks = {name: {'state': 'pass'} for name in ('condition', 'determinant', 'period_error', 'rotation_deg', 'row_cosine')}
        mapping['qc'].update(refinement={'passed': True}, distortion=dict(unresolved_count=0, checks=checks))

    bundle = _write_sealed_bundle(tmp_path / 'source', with_implicit=implicit, mutate_mapping=fields)
    mapping = json.loads((bundle / 'ntop_mapping.json').read_bytes())
    plan = build.BuildPlan(plan_sha256=mapping['plan_sha256'], source_sha256='e' * 64, revision=1, topology='Gyroid',
                           plan_K=k, stage=stage, profile_id=_uid(), profile_revision=1, include_implicit=implicit,
                           t_shell_mm=1.5 if stage == 'shell_ntop' else None)
    policy = build.load_policy()
    entry = build._select(plan, policy)
    folder = tmp_path / '中文 模板'
    folder.mkdir()
    template = folder / entry['filename']
    template.write_bytes(json.dumps(_schema(entry)).encode())
    entry.update(bytes=template.stat().st_size, sha256=bridge._sha256_file(template))
    monkeypatch.setattr(build, 'load_policy', lambda: policy)
    mock = tmp_path / '模拟 命令.py'
    mock.write_text(_ENGINE, encoding='utf-8')
    runner = bridge._run_process

    def run(args, *a, **kw):
        assert str(args[0]) == sys.executable
        return runner([sys.executable, '-I', '-S', '-B', mock, *args[1:]], *a, **kw)

    monkeypatch.setattr(bridge, '_run_process', run)

    @contextmanager
    def pin(path):
        yield path, None

    monkeypatch.setattr(exe_trust, '_pin', pin)
    monkeypatch.setattr(exe_trust, '_authenticode', lambda *a: ('nTopology, Inc.',))
    return plan, build.Local(Path(sys.executable), folder), bundle, template


def _args(base, checked, bundle):
    return dict(staging_dir=base / 'out', work_dir=base / 'private', bundle_dir=bundle,
                expected_provenance_sha256=bridge._sha256_file(bundle / 'provenance.json'),
                execution_sha256=checked['execution_sha256'], request_id=_uid(), job_id=_uid(),
                confirmed_transfer_sha256=checked.get('transfer_sha256'))


@contextmanager
def _server(tmp_path, local, token, monkeypatch):
    runtime = bridge.BridgeRuntime(ntopcl_exe=sys.executable, templates_dir=local.templates_dir,
                                   work_dir=tmp_path / 'server', token=token)
    server = bridge._BridgeHTTPServer(('127.0.0.1', 0), runtime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = bridge.validate_origin
    url = f'http://127.0.0.1:{server.server_port}'

    def allow_loopback(origin, **kw):
        assert origin == url
        return original(origin, loopback=True)

    monkeypatch.setattr(bridge, 'validate_origin', allow_loopback)
    try:
        yield build.Remote(url), runtime
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
        thread.join(5)


@pytest.mark.parametrize('stage,k,implicit', [('phase_ntop', 4, False), ('shell_ntop', 12, True)])
def test_local_and_remote_same_inputs_and_audits(tmp_path, monkeypatch, stage, k, implicit):
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, stage, k, implicit)
    token = 'test_Sentinel+/' + _uid()
    monkeypatch.setenv('TM1_NTOP_TOKEN', token)
    check = build.check_environment(plan, local, work_dir=tmp_path / 'check')
    assert check['template_verified'] and check['schema_verified'] and 'transfer_sha256' not in check
    local_args = _args(tmp_path / 'local', check, bundle)
    staged = build.run_ntop_build(plan, local, **local_args)
    assert staged['probes']['count'] == (16 if implicit else 15)
    assert staged['closure_rel'] == 0
    assert len([f for f in local_args['staging_dir'].rglob('*') if f.is_file()]) == (21 if implicit else 20)
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        preflight = build.check_environment(plan, remote, token=token, work_dir=tmp_path / 'check-remote')
        assert not runtime._jobs and preflight['execution_sha256'] != check['execution_sha256']
        args = _args(tmp_path / 'remote', preflight, bundle)
        with pytest.raises(build.BuildError, match='build_changed'):
            build.run_ntop_build(plan, remote, token=token, **dict(args, confirmed_transfer_sha256=None))
        assert not runtime._jobs
        phases = []
        pulled = build.run_ntop_build(plan, remote, token=token, progress=phases.append, **args)
        assert phases[-1] == 'auditing' and len(runtime._jobs) == 1
        assert pulled['tree']['artifacts'] == staged['tree']['artifacts']
        for field in ('content_sha256', 'probes', 'volumes_mm3', 'closure_rel'):
            assert staged[field] == pulled[field]
        assert pulled['remote_job_id'] == runtime.lookup_request(args['request_id']).job_id
        directory = args['staging_dir']
        proof = json.loads((directory / 'build_receipt.json').read_bytes())
        assert proof['plan_K'] == k and proof['template_K'] == 4
        rows = [[role, m['name'], m['bytes'], m['sha256']] for role, group in (
            ('bundle', proof['bundle']['files']), ('root', proof['artifacts'])) for m in group]
        assert hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest() == pulled['content_sha256']
        rows.append(['root', 'build_receipt.json', (directory / 'build_receipt.json').stat().st_size, pulled['receipt_sha256']])
        assert hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest() == pulled['tree_sha256']
        for path in tmp_path.rglob('*'):
            if path.is_file():
                raw = path.read_bytes()
                assert all(s not in raw for s in (token.encode(), quote(token, safe='').encode(), base64.b64encode(token.encode())))
                if path.is_relative_to(directory):
                    assert all(s not in raw for s in (str(tmp_path).encode(), remote.origin.encode(), b'private-directory'))
        assert token not in repr(pulled)
        (directory / 'model.ntop').write_bytes(b'changed')
        with pytest.raises(build.BuildError, match='output_invalid'):
            build.verify_tree(directory, pulled)


def test_local_preflight_fails_closed(tmp_path, monkeypatch):
    plan, local, bundle, template = _case(tmp_path, monkeypatch, 'shell_ntop', 8)
    check = build.check_environment(plan, local, work_dir=tmp_path / 'check')
    assert check['plan_K'] == 8
    with pytest.raises(build.BuildError, match='template_missing'):
        build.check_environment(replace(plan, topology='Diamond'), local, work_dir=tmp_path / 'check')
    for bad in (replace(plan, plan_K=5), replace(plan, plan_K=True), replace(plan, t_shell_mm=.2),
                replace(plan, t_shell_mm=True), replace(plan, t_shell_mm=float('inf'))):
        with pytest.raises(build.BuildError):
            build.check_environment(bad, local, work_dir=tmp_path / 'check')
    with pytest.raises(build.BuildError, match='build_changed'):
        build.run_ntop_build(replace(plan, profile_revision=2), local, **_args(tmp_path / 'rev', check, bundle))
    with pytest.raises(build.BuildError, match='stale_source'):
        build.run_ntop_build(plan, local, **dict(_args(tmp_path / 'anchor', check, bundle),
                                               expected_provenance_sha256='0' * 64))
    template.write_bytes(b'x' * template.stat().st_size)
    with pytest.raises(build.BuildError, match='template_mismatch'):
        build.run_ntop_build(plan, local, **_args(tmp_path / 'replaced', check, bundle))


def test_signer_version_and_optional_exe_pin(tmp_path, monkeypatch):
    plan, local, _, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    policy = build.load_policy()
    calls = []

    def version(*a, **kw):
        calls.append(a)
        return 'nTop 6.6.2'

    monkeypatch.setattr(bridge, 'engine_version', version)
    for signer in [(), ('nTopology, Inc. Backup',), ('nTop Inc.', 'another company')]:
        monkeypatch.setattr(exe_trust, '_authenticode', lambda *a: signer)
        with pytest.raises(build.BuildError, match='engine_untrusted'):
            build.check_environment(plan, local, work_dir=tmp_path / 'check')
    monkeypatch.setattr(exe_trust, '_authenticode', lambda *a: ('nTopology, Inc.',))
    policy['allowed_exe_sha256'] = ['0' * 64]
    with pytest.raises(build.BuildError, match='engine_untrusted'):
        build.check_environment(plan, local, work_dir=tmp_path / 'check')
    assert not calls
    policy['allowed_exe_sha256'] = [bridge._sha256_file(local.exe)]
    assert build.check_environment(plan, local, work_dir=tmp_path / 'check')['engine_version'] == '6.6.2'
    assert len(calls) == 1
    for text in ('nTop 6.6.3', '6.6.2\nanother', 'nTop 6.6.20', '6.6.2-extra', 'x 6.6.2'):
        with pytest.raises(ValueError):
            exe_trust.parse_version(text, policy)


def test_windows_candidate_filter_and_untrusted_path(tmp_path):
    for path in (r'\\?\C:\nTopCL.exe', r'\\server\share\ntopcl.exe', r'\\.\ntopcl.exe', r'C:\a:x\ntopcl.exe',
                 r'..\ntopcl.exe', 'C:ntopcl.exe', r'C:\ntopcl.exe:evil', r'C:\x\..\ntopcl.exe', r'C:\ntopcl.cmd'):
        with pytest.raises(ValueError):
            exe_trust._local_path(path)
    fake = tmp_path / 'nTopCL.exe'
    fake.write_bytes(b'not a PE')
    with pytest.raises(ValueError):
        with exe_trust._pin(fake):
            pytest.fail('Unsigned executable accepted')
    if sys.platform == 'win32':
        found = exe_trust.discover_candidates(f';.;relative;{tmp_path};;{tmp_path};')
        assert found.count(fake) == 1 and all(p.is_absolute() for p in found)
        with pytest.raises(ValueError):
            exe_trust._authenticode(fake, None)
    else:
        assert not exe_trust.discover_candidates(str(tmp_path))


@pytest.mark.parametrize('phase', ['revalidating', 'packing', 'modeling', 'auditing'])
def test_cancel_local_boundaries(tmp_path, monkeypatch, phase):
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    check = build.check_environment(plan, local, work_dir=tmp_path / 'check')
    args = _args(tmp_path / 'job', check, bundle)
    seen = []
    with pytest.raises(build.BuildError, match='cancelled'):
        build.run_ntop_build(plan, local, progress=seen.append, cancel=lambda: phase in seen, **args)
    assert not (args['staging_dir'] / 'build_receipt.json').exists()


def _study_store(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tm1.applications.worker import study_store
    from tm1.applications.worker.history_store import _resolve_root_final_path

    root = tmp_path / 'ws'
    root.mkdir()
    history = SimpleNamespace(root=root, _root_final_path=_resolve_root_final_path(root), v1_dir=root / 'v1',
                              session_id=_uid() + '-1', hx=True, job_dir=lambda sid, jid: root / sid / jid)
    service = SimpleNamespace(history=history, build_fingerprint=dict(engine_commit=None, digest='0' * 64, libraries=[]),
                              ensure_idle=lambda: None, store=SimpleNamespace(jobs={}, accept=lambda *a, **kw: (kw, True)),
                              spawn=lambda job: None, children={}, helper=None)
    monkeypatch.setattr(study_store, 'freeze_compute', lambda *args: (1, {}))
    return study_store.StudyStore(service)


def _restart(store, reverse):
    from tm1.applications.worker import ntop_build as nb
    store.close()
    cold = type(store)(store.service)
    assert not cold.invalid_requests
    before = cold.ntop_pending.copy()
    cold.ntop_pending.clear()
    for rid in sorted(cold.jobs.values(), reverse=reverse):
        nb.track(cold, cold.request(rid))
    assert cold.ntop_pending == before
    return cold


@pytest.mark.parametrize('fault', [
    'submitting', 'queued', 'completed', 'outputs', 'lookup', 'published', 'unknown', 'aborted',
    'accept', 'spawn', 'pointer', 'registered',
])
def test_remote_delivery_recovery(tmp_path, monkeypatch, fault):
    import time
    from contextlib import ExitStack
    from dataclasses import asdict
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb
    from tm1.applications.worker.study_protocol import CONTRACT

    store = _study_store(tmp_path, monkeypatch)
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        args = _args(tmp_path / 'build', check, bundle)
        rid = args['request_id']
        work = store.base / '_ntop' / rid / 'run'
        args['work_dir'] = work
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id)
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        job = dict(request_id=rid, job_id=args['job_id'])
        accepted = dict(task=task, ntop=info, job=job, intent='a' * 64)
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent=accepted['intent'], settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        store.save(r, exclusive=True)
        store.active = job
        posts, lookups = [], []
        post, lookup, record, mkdir = bridge.remote_submit, bridge.remote_lookup, build._record, Path.mkdir

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            reply = post(*a, **kw)
            if fault == 'lookup':
                raise ConnectionError('response lost')
            return reply

        def locate(origin, request_id, **kw):
            lookups.append(request_id)
            return lookup(origin, request_id, **kw)

        def fail_write(path, row, **kw):
            if fault == row['state'] or fault == 'queued' and row['state'] == 'running':
                raise OSError(28, token)
            record(path, row, **kw)

        def fail_directory(path, *a, **kw):
            if path == work / 'outputs':
                raise OSError(5, token)
            mkdir(path, *a, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, accepted, args['expected_provenance_sha256'], None)

        def recover(action, **kw):
            return nb.recover(store, dict(request_id=rid, action=action, **kw))

        def fetch():
            attempt = _uid()
            nb.bind(store, dict(bind, request_id=attempt))
            return recover('fetch', recovery_id=attempt)['job']

        def confirm(row, staged, outcome):
            row.update(state='publishing', staged=staged)
            store.save(row)
            ack = dict(v=1, job=row['job'], outcome=outcome, plan_sha256=plan.plan_sha256,
                       execution_sha256=check['execution_sha256'],
                       **{key: staged[key] if outcome == 'published' else None for key in nb.DIGESTS})
            nb.ack(store, ack)
            return ack

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        monkeypatch.setattr(bridge, 'remote_lookup', locate)
        if fault in ('published', 'unknown', 'aborted'):
            staged = build.run_ntop_build(plan, remote, token=token, progress=progress, **args)
            ack = confirm(r, staged, fault)
            store = _restart(store, True)
            assert recover('inspect')['pending'] == (fault != 'published')
            if fault != 'aborted':
                with pytest.raises(ProtocolError):
                    fetch()
                assert posts == [rid]
                store.close()
                return
            with pytest.raises(ProtocolError):
                recover('cancel', recovery_id=_uid())
        else:
            with monkeypatch.context() as patch:
                patch.setattr(build, '_record', fail_write)
                if fault not in ('submitting', 'queued', 'completed', 'lookup'):
                    patch.setattr(Path, 'mkdir', fail_directory)
                with pytest.raises(build.BuildError) as exc:
                    build.run_ntop_build(plan, remote, token=token, progress=progress, **args)
            store.finish(r, nb.failure(exc.value, None))
            assert token not in str(store.snapshot(r))
            assert recover('inspect')['pending'] == (fault != 'submitting')
            store = _restart(store, False)
            if fault == 'submitting':
                assert not posts and not recover('inspect')['pending'] and r['error']['code'] == 'disk_full'
                assert not (work / 'remote_intent.json').exists()
                store.close()
                return
            intent = nb._remote_intent(store, r)
            assert intent['request_id'] == rid
            if fault == 'queued':
                assert intent['state'] == 'submitting' and r['remote_job_id'] == runtime.lookup_request(rid).job_id
            if fault == 'completed':
                assert intent['job_id'] and not intent.get('output_files')
            expected = {'queued': 'remote_unreachable', 'completed': 'remote_unreachable', 'lookup': 'submit_unknown'}
            assert recover('inspect')['code'] == expected.get(fault, 'download_pending')
        if fault in ('accept', 'spawn', 'pointer', 'registered'):
            for previous in (0, 2):
                for _ in range(previous):
                    started = fetch()
                    store.finish(store.by_job(started), nb.failure(build.BuildError('download_pending'), None))
                prior = recover('inspect')['job']

                def stop(*args, **kw):
                    if fault == 'pointer':
                        raise InterruptedErrorBeforeSpawn
                    if fault == 'registered':
                        jid = args[0]['job_id']
                        store.service.children[jid] = True
                        store.service.history.job_dir(store.sid, jid).mkdir(parents=True)
                    raise OSError(5, 'startup failure')

                class InterruptedErrorBeforeSpawn(BaseException):
                    pass

                with monkeypatch.context() as patch:
                    if fault == 'accept':
                        patch.setattr(store.service.store, 'accept', stop)
                    else:
                        patch.setattr(store.service, 'spawn', stop)
                    with pytest.raises((OSError, InterruptedErrorBeforeSpawn)):
                        fetch()
                if fault in ('accept', 'spawn'):
                    assert recover('inspect')['job'] == prior and store.active is None
                store.service.children.clear()
                store = _restart(store, bool(previous))
                assert recover('inspect')['pending']
                assert (recover('inspect')['job'] == prior) == (fault != 'registered')
        assert recover('inspect')['pending']
        original = runtime.lookup_request(rid).job_id
        deadline = time.monotonic() + 5
        while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
            assert time.monotonic() < deadline
            time.sleep(0.02)
        job = fetch()
        current = store.by_job(job)
        folder = store.folder(current)
        with ExitStack() as stack:
            staged = nb._recover_run(store.root, folder, store.get(folder / 'accepted.json'), remote, token,
                                     lambda: False, lambda phase: None, stack, SimpleNamespace())
        assert staged['remote_job_id'] == original and staged['request_id'] == rid
        assert posts == [rid] and lookups == ([rid] if fault == 'lookup' else [])
        published = confirm(current, staged, 'published')
        for reverse in (True, False):
            store = _restart(store, reverse)
            assert recover('inspect')['ack'] == published and not store.ntop_pending
            if fault == 'aborted':
                assert store.request(rid)['ack'] == ack
            with pytest.raises(ProtocolError):
                fetch()
        assert posts == [rid]
        store.close()


def test_remote_unknown_and_download_pending(tmp_path, monkeypatch):
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        original = bridge.remote_submit

        def drop(*a, **kw):
            original(*a, **kw)
            raise ConnectionError(token)

        with monkeypatch.context() as patch:
            patch.setattr(bridge, 'remote_submit', drop)
            args = _args(tmp_path / 'unknown', check, bundle)
            with pytest.raises(build.BuildError, match='submit_unknown') as raised:
                build.run_ntop_build(plan, remote, token=token, **args)
            assert token not in repr(raised.value) and len(runtime._jobs) == 1
            intent = json.loads((args['work_dir'] / 'remote_intent.json').read_bytes())
            assert intent['job_id'] is None
            recovered = bridge.remote_lookup(remote.origin, intent['request_id'], token=token)
            assert recovered['manifest_digest'] == intent['manifest_digest']

        def wrong_bytes(origin, job, member, path, **opts):
            return fetch(origin, job, dict(member, sha256='0' * 64), path, **opts)

        fetch = bridge.fetch_verified_file
        monkeypatch.setattr(bridge, 'fetch_verified_file', wrong_bytes)
        args = _args(tmp_path / 'pending', check, bundle)
        with pytest.raises(build.BuildError, match='download_pending'):
            build.run_ntop_build(plan, remote, token=token, **args)
        assert not (args['staging_dir'] / 'build_receipt.json').exists()
        assert len(runtime._jobs) == 2
        intent = json.loads((args['work_dir'] / 'remote_intent.json').read_bytes())
        assert intent['job_id'] and len(intent['output_files']) == 3


def test_remote_cancellation_outcomes(tmp_path, monkeypatch):
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        opts = dict(token=token)
        seen = []
        with pytest.raises(build.BuildError, match='cancelled'):
            build.run_ntop_build(plan, remote, progress=seen.append, cancel=lambda: 'uploading' in seen,
                                 **opts, **_args(tmp_path / 'before', check, bundle))
        assert not runtime._jobs
        with monkeypatch.context() as patch:
            def wait(*a, cancel, **kw):
                while not cancel():
                    threading.Event().wait(.01)
                raise bridge.Cancelled()

            patch.setattr(bridge, 'execute_notebook', wait)
            for code in ('cancelled', 'cancel_unknown'):
                if code == 'cancel_unknown':
                    patch.setattr(bridge, 'remote_cancel', lambda *a, **kw: {})
                args = _args(tmp_path / code, check, bundle)
                seen = []
                with pytest.raises(build.BuildError, match=code):
                    build.run_ntop_build(plan, remote, progress=seen.append,
                                         cancel=lambda: 'modeling' in seen, **opts, **args)
                rec = runtime.lookup_request(args['request_id'])
                if code == 'cancelled':
                    assert rec.state == 'cancelled'
                else:
                    runtime.cancel_job(rec.job_id)
        seen = []
        with pytest.raises(build.BuildError, match='save_cancelled'):
            build.run_ntop_build(plan, remote, progress=seen.append, cancel=lambda: 'downloading' in seen,
                                 **opts, **_args(tmp_path / 'after', check, bundle))


def test_transport_rejects_downgrade_before_send(monkeypatch):
    monkeypatch.setattr(bridge, 'build_opener', lambda *a: pytest.fail('Unexpected network access'))
    for origin in ('http://100.100.100.100:8765', 'http://127.0.0.1:8765', 'http://10.0.0.1',
                   'https://user@host', 'https://*.test', 'https://host?key', 'https://host/path', 'https://host#'):
        with pytest.raises(ValueError):
            bridge.remote_json(origin, '/health', token='dummy-token')
    for token in ('', 'tiny', 'bad\r\ntoken', 'x' * 4097):
        with pytest.raises(ValueError):
            bridge.remote_json('https://example.test', '/health', token=token)
    assert bridge.validate_origin('https://example.test/') == 'https://example.test'
    with pytest.raises(ValueError):
        bridge.validate_origin('http://10.0.0.1', allow_tailscale_http=True)
    http = 'http://100.100.100.100:8765'
    monkeypatch.setattr(bridge, '_tail_interface', lambda host: 7)
    assert bridge.validate_origin(http, allow_tailscale_http=True) == http
    with pytest.raises(ValueError):
        bridge.validate_origin(http, allow_tailscale_http=1)


def test_route_changes_before_bearer(monkeypatch):
    seen = []
    addresses = iter([7, 9])

    class Connection:
        def settimeout(self, _):
            pass

        def setsockopt(self, proto, opt, index):
            assert index == b'\0\0\0\7'

        def connect(self, peer):
            self.peer = peer

        def getpeername(self):
            return self.peer

        def getsockname(self):
            return ('100.100.100.101', 555)

        def sendall(self, data):
            seen.append(data)

        def close(self):
            pass

    monkeypatch.setattr(bridge, '_tail_interface', lambda host: next(addresses))
    monkeypatch.setattr(bridge.socket, 'socket', lambda *a: Connection())
    conn = bridge._DirectHTTP('100.100.100.100', 8765, timeout=1)
    with pytest.raises(ValueError, match='untrusted_transport'):
        conn.request('GET', '/', headers={'Authorization': 'Bearer dummy-token'})
    assert not seen


@pytest.mark.parametrize(('member', 'replacement', 'code'), [
    ('model.ntop', b'changed', 'output_invalid'),
    ('output.json', b'[{"name":"Volumes_mm3","value":[]}]', 'volume_failed'),
    ('probe_values.csv', b'x,y,z\n0,1,2\n', 'probe_failed'),
])
def test_reject_tampering_before_audit(tmp_path, monkeypatch, member, replacement, code):
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    checked = build.check_environment(plan, local, work_dir=tmp_path / 'check')
    args = _args(tmp_path / 'build', checked, bundle)

    def mutate(phase):
        if phase == 'auditing':
            (args['staging_dir'] / member).write_bytes(replacement)

    with pytest.raises(build.BuildError, match=code):
        build.run_ntop_build(plan, local, progress=mutate, **args)
    assert not (args['staging_dir'] / 'build_receipt.json').exists()


def test_cancel_schema_and_license_wait(tmp_path, monkeypatch):
    plan, local, _, template = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    with build._LICENSE, pytest.raises(build.BuildError, match='cancelled'):
        with build._errors('engine_untrusted'), bridge.license_slot(build._LICENSE, lambda: True):
            pytest.fail('Busy license acquired')
    ready = threading.Event()
    real = bridge._run_process

    def cancel_schema(argv, *a, **kw):
        if '-t' in argv:
            ready.set()
        return real(argv, *a, **kw)

    monkeypatch.setattr(bridge, '_run_process', cancel_schema)
    with pytest.raises(build.BuildError, match='cancelled'):
        build.check_environment(plan, local, work_dir=tmp_path / 'check', cancel=ready.is_set)
    assert ready.is_set() and template.exists() and not build._LICENSE.locked()


@pytest.mark.parametrize('scenario', ['audited', 'queued', 'lookup'])
@pytest.mark.parametrize('stage', ['write', 'fsync', 'replace'])
@pytest.mark.parametrize('failures', [1, 2])
def test_parent_persistence_faults_preserve_recovery(tmp_path, monkeypatch, scenario, stage, failures):
    import io
    import os
    import time
    from concurrent.futures import Future
    from contextlib import ExitStack
    from dataclasses import asdict
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb
    from tm1.applications.worker.job_store import publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    store = _study_store(tmp_path, monkeypatch)
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        rid = _uid()
        jid = _uid()
        job = dict(request_id=rid, job_id=jid)
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id,
                    execution_sha256=check['execution_sha256'])
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent='a' * 64, settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        accepted = dict(r, task=task, ntop=info, software=store.software)
        r['accepted_sha256'] = nb.digest(accepted)
        store.save(r, exclusive=True)
        store.active = job
        store.jobs[jid] = rid
        folder = store.folder(r)
        folder.mkdir(parents=True)
        store.put(folder / 'accepted.json', accepted, exclusive=True)
        work = store.base / '_ntop' / rid / 'run'
        expected_prov = bridge._sha256_file(bundle / 'provenance.json')
        posts, lookups = [], []
        post, lookup, record = bridge.remote_submit, bridge.remote_lookup, build._record

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            reply = post(*a, **kw)
            if scenario == 'lookup':
                raise ConnectionError('response lost')
            return reply

        def locate(origin, request_id, **kw):
            lookups.append(request_id)
            return lookup(origin, request_id, **kw)

        def fail_queued(path, row, **kw):
            if scenario == 'queued' and row['state'] in ('queued', 'running'):
                raise OSError(28, 'disk full')
            record(path, row, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, dict(task=task, ntop=info, job=job, intent=r['intent']),
                             expected_prov, None)

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        monkeypatch.setattr(bridge, 'remote_lookup', locate)
        out = folder / 'out'
        jobdir = store.service.history.job_dir(store.sid, jid)
        jobdir.mkdir(parents=True)
        if scenario == 'audited':
            staged = build.run_ntop_build(
                plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                token=token, progress=progress,
            )
            store.put(folder / 'projection.json', staged, exclusive=True)
            snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False, latest={},
                        outputs={}, summary=dict(projection=nb.digest(staged), export_sha256=expected_prov),
                        error=None)
            publish_json(jobdir / 'terminal.json', snap)
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_result(nb.verified_result(store, r, snap))
        else:
            with monkeypatch.context() as patch:
                patch.setattr(build, '_record', fail_queued)
                with pytest.raises(build.BuildError) as exc:
                    build.run_ntop_build(
                        plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                        expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                        request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                        token=token, progress=progress,
                    )
            snap = dict(nb.failure(exc.value, None), last_seq=2, pause_requested=False,
                        cancel_requested=False, latest={})
            publish_json(jobdir / 'terminal.json', snap)

        remaining = [failures]
        req_path = store.requests / (rid + '.json')
        real_fsync, real_replace, real_open = os.fsync, os.replace, Path.open

        def fail_fsync(fd):
            if remaining[0] > 0:
                remaining[0] -= 1
                raise OSError(28, 'disk full on fsync')
            return real_fsync(fd)

        def fail_replace(src, dst):
            if Path(dst) == req_path and remaining[0] > 0:
                remaining[0] -= 1
                raise OSError(28, 'disk full on replace')
            return real_replace(src, dst)

        def fail_open(self, mode='r', *a, **kw):
            handle = real_open(self, mode, *a, **kw)
            if self.parent == store.requests and self.name.startswith(f'.{rid}.json-') and 'x' in mode and remaining[0] > 0:
                remaining[0] -= 1

                class BrokenWriter(io.RawIOBase):
                    def write(self, data):
                        raise OSError(28, 'disk full on write')

                    def close(self):
                        handle.close()

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        handle.close()

                return BrokenWriter()
            return handle

        fake_job = SimpleNamespace(job_id=jid, snapshot=lambda: snap)
        with monkeypatch.context() as patch:
            if stage == 'fsync':
                patch.setattr(os, 'fsync', fail_fsync)
            elif stage == 'replace':
                patch.setattr(os, 'replace', fail_replace)
            else:
                patch.setattr(Path, 'open', fail_open)
            if failures == 2:
                with pytest.raises(OSError):
                    if scenario == 'audited':
                        store.ntop_audited(job, snap, fut)
                    else:
                        store.settle(fake_job)
                disk = store.request(rid)
                assert disk['state'] == ('settling' if scenario == 'audited' else 'submitted')
                assert disk['error'] is None and not disk['settled']
            else:
                if scenario == 'audited':
                    store.ntop_audited(job, snap, fut)
                else:
                    store.settle(fake_job)
                disk = store.request(rid)
                if scenario == 'audited':
                    assert disk['state'] == 'publishing' and disk['error'] is None and not disk['settled']
                    assert store.active == job and rid in store.ntop_pending
                else:
                    expected_err = 'disk_full' if scenario == 'queued' else 'submit_unknown'
                    expected_rec = 'remote_unreachable' if scenario == 'queued' else 'submit_unknown'
                    assert disk['state'] == 'failed' and disk['error']['code'] == expected_err
                    assert store.snapshot(disk)['error']['recovery_code'] == expected_rec
                    assert store.active is None and rid in store.ntop_pending
        assert not list(store.requests.glob(f'.{rid}.json-*.tmp'))
        for reverse in (False, True):
            store = _restart(store, reverse)
            inspected = nb.recover(store, dict(request_id=rid, action='inspect'))
            assert inspected['pending'] is True
            if scenario == 'audited':
                assert inspected['state'] == 'publishing' and inspected['code'] == 'publish_unknown'
                with pytest.raises(ProtocolError):
                    nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=_uid()))
            else:
                expected_rec = 'remote_unreachable' if scenario == 'queued' else 'submit_unknown'
                assert inspected['code'] == expected_rec
        if scenario != 'audited':
            original = runtime.lookup_request(rid).job_id
            deadline = time.monotonic() + 5
            while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
                assert time.monotonic() < deadline
                time.sleep(0.02)
            attempt = _uid()
            nb.bind(store, dict(bind, request_id=attempt))
            rec_job = nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))['job']
            current = store.by_job(rec_job)
            cur_folder = store.folder(current)
            with ExitStack() as stack:
                recovered_staged = nb._recover_run(
                    store.root, cur_folder, store.get(cur_folder / 'accepted.json'), remote, token,
                    lambda: False, lambda phase: None, stack, SimpleNamespace(),
                )
            assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
            assert lookups == ([rid] if scenario == 'lookup' else [])
        assert posts == [rid]
        store.close()


@pytest.mark.parametrize('previous_attempts', [0, 2])
@pytest.mark.parametrize('mode', ['capacity', 'capacity_crash_before_settle', 'popen_error', 'pointer_crash'])
def test_recovery_pre_handoff_failures_with_real_job_store(tmp_path, monkeypatch, previous_attempts, mode):
    import subprocess
    import time
    from contextlib import ExitStack
    from dataclasses import asdict
    from queue import Queue
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import compute_settings, control, ntop_build as nb, study_store
    from tm1.applications.worker.history_store import _resolve_root_final_path
    from tm1.applications.worker.job_store import JobStore, publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    root = tmp_path / 'ws'
    root.mkdir()
    sid = _uid() + '-1'
    jobs_root = root / 'v1' / 'jobs' / sid
    jobs_root.mkdir(parents=True)
    publish_json(root / 'v1' / 'compute_settings.json', dict(revision=1, choice=dict(mode='manual', threads=2)))
    job_store = JobStore(jobs_root)
    history = SimpleNamespace(
        root=root, _root_final_path=_resolve_root_final_path(root), v1_dir=root / 'v1',
        session_id=sid, hx=True,
        job_dir=lambda s, jid: root / 'v1' / 'jobs' / s / jid,
        on_job_settled=lambda job: None,
    )

    class RealSpawnService:
        def __init__(self):
            self.history = history
            self.store = job_store
            self.build_fingerprint = dict(engine_commit=None, digest='0' * 64, libraries=[])
            self.children = {}
            self.helper = None
            self.incoming = Queue()
            self.studies = None

        def ensure_idle(self):
            pass

        _record_settled = control.Service._record_settled
        spawn = control.Service.spawn

    service = RealSpawnService()
    store = study_store.StudyStore(service)
    service.studies = store

    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        args = _args(tmp_path / 'build', check, bundle)
        rid = args['request_id']
        work = store.base / '_ntop' / rid / 'run'
        args['work_dir'] = work
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id)
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        job = dict(request_id=rid, job_id=args['job_id'])
        accepted = dict(task=task, ntop=info, job=job, intent='a' * 64)
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=2, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent=accepted['intent'], settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        store.save(r, exclusive=True)
        store.active = job
        posts = []
        post = bridge.remote_submit

        def submit_post(*a, **kw):
            posts.append(kw['request_id'])
            return post(*a, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, accepted, args['expected_provenance_sha256'], None)

        monkeypatch.setattr(bridge, 'remote_submit', submit_post)
        staged = build.run_ntop_build(plan, remote, token=token, progress=progress, **args)
        r.update(state='publishing', staged=staged)
        store.save(r)
        aborted_ack = dict(v=1, job=r['job'], outcome='aborted', plan_sha256=plan.plan_sha256,
                           execution_sha256=check['execution_sha256'],
                           **{k: None for k in nb.DIGESTS})
        nb.ack(store, aborted_ack)

        def recover(action, **kw):
            return nb.recover(store, dict(request_id=rid, action=action, **kw))

        # Run 0 or 2 prior failed recovery attempts so origin chain has depth 0 or 2.
        monkeypatch.setattr(compute_settings, 'available_threads', lambda: 2)
        monkeypatch.setattr(study_store, 'available_threads', lambda: 2)
        for _ in range(previous_attempts):
            attempt = _uid()
            nb.bind(store, dict(bind, request_id=attempt))
            with monkeypatch.context() as patch:
                patch.setattr(service, 'spawn', lambda j: None)
                started = recover('fetch', recovery_id=attempt)['job']
            store.finish(store.by_job(started), nb.failure(build.BuildError('download_pending'), None))

        prior = recover('inspect')['job']
        prior_ack = recover('inspect')['ack']
        popen_calls = []

        def fake_popen(*a, **kw):
            popen_calls.append(a)
            raise OSError(5, 'cannot launch child')

        threads_now = [2]
        real_spawn = service.spawn

        def drop_then_spawn(j):
            if mode in ('capacity', 'capacity_crash_before_settle'):
                threads_now[0] = 1
            return real_spawn(j)

        attempt = _uid()
        nb.bind(store, dict(bind, request_id=attempt))

        class CrashBeforeSpawn(BaseException):
            pass

        with monkeypatch.context() as patch:
            patch.setattr(compute_settings, 'available_threads', lambda: threads_now[0])
            patch.setattr(study_store, 'available_threads', lambda: threads_now[0])
            patch.setattr(subprocess, 'Popen', fake_popen)
            if mode == 'pointer_crash':
                patch.setattr(service, 'spawn', lambda j: (_ for _ in ()).throw(CrashBeforeSpawn()))
                with pytest.raises(CrashBeforeSpawn):
                    recover('fetch', recovery_id=attempt)
            elif mode == 'capacity_crash_before_settle':
                patch.setattr(service, 'spawn', drop_then_spawn)
                patch.setattr(store, 'settle', lambda j: (_ for _ in ()).throw(CrashBeforeSpawn()))
                with pytest.raises(CrashBeforeSpawn):
                    recover('fetch', recovery_id=attempt)
            else:
                patch.setattr(service, 'spawn', drop_then_spawn)
                snap = recover('fetch', recovery_id=attempt)
                if mode == 'capacity':
                    assert snap['state'] == 'failed' and snap['settled'] and snap['error']['code'] == 'capacity'
                    assert len(popen_calls) == 0
                else:
                    assert snap['state'] == 'interrupted' and snap['settled']
                    assert len(popen_calls) == 1
                assert recover('inspect')['job'] == prior
                assert recover('inspect')['ack'] == prior_ack
                assert recover('inspect')['pending'] is True
                assert store.active is None

        # Cold restart in both forward and reverse order.
        for reverse in (False, True):
            store.close()
            store = study_store.StudyStore(service)
            service.studies = store
            assert not store.invalid_requests
            before = store.ntop_pending.copy()
            store.ntop_pending.clear()
            for req_id in sorted(store.jobs.values(), reverse=reverse):
                nb.track(store, store.request(req_id))
            assert store.ntop_pending == before
            inspected = recover('inspect')
            assert inspected['pending'] is True and inspected['code'] == 'download_pending'
            if mode != 'pointer_crash':
                assert inspected['job'] == prior and inspected['ack'] == prior_ack
                if mode in ('capacity', 'capacity_crash_before_settle'):
                    assert store.request(attempt)['error']['code'] == 'capacity'
            else:
                assert inspected['job']['request_id'] == attempt
                assert store.request(attempt)['state'] == 'interrupted'

        # Verify original remote job is still fetchable and POST stays 1.
        monkeypatch.setattr(compute_settings, 'available_threads', lambda: 2)
        monkeypatch.setattr(study_store, 'available_threads', lambda: 2)
        final_attempt = _uid()
        nb.bind(store, dict(bind, request_id=final_attempt))
        with monkeypatch.context() as patch:
            patch.setattr(service, 'spawn', lambda j: None)
            rec_job = recover('fetch', recovery_id=final_attempt)['job']
        cur = store.by_job(rec_job)
        cur_folder = store.folder(cur)
        original = runtime.lookup_request(rid).job_id
        deadline = time.monotonic() + 5
        while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
            assert time.monotonic() < deadline
            time.sleep(0.02)
        with ExitStack() as stack:
            recovered_staged = nb._recover_run(
                store.root, cur_folder, store.get(cur_folder / 'accepted.json'), remote, token,
                lambda: False, lambda phase: None, stack, SimpleNamespace(),
            )
        assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
        # Confirm published / unknown restrictions remain closed and withdraw_record refuses them.
        cur.update(state='publishing', staged=recovered_staged)
        store.save(cur)
        store.active = cur['job']
        published_ack = dict(v=1, job=cur['job'], outcome='published', plan_sha256=plan.plan_sha256,
                             execution_sha256=check['execution_sha256'],
                             **{k: recovered_staged[k] for k in nb.DIGESTS})
        nb.ack(store, published_ack)
        assert store.request(rid)['ack'] == aborted_ack
        assert not store.ntop_pending
        with pytest.raises(ProtocolError):
            recover('fetch', recovery_id=_uid())
        # Forged rollback to a published predecessor must be rejected.
        fake_rec = dict(job=dict(request_id=_uid(), job_id=_uid()), original_request_id=rid,
                        previous_request_id=cur['job']['request_id'])
        origin_doc = store.request(rid)
        origin_doc['recovery_id'] = fake_rec['job']['request_id']
        store.save(origin_doc)
        with pytest.raises(ProtocolError):
            nb.withdraw_record(store, fake_rec)
        assert posts == [rid]
        store.close()
        job_store.close()


def test_corrupt_projection_still_fails_evidence_invalid(tmp_path, monkeypatch):
    from concurrent.futures import Future
    from tm1.applications.worker import ntop_build as nb
    from tm1.applications.worker.study_protocol import CONTRACT

    store = _study_store(tmp_path, monkeypatch)
    rid, jid = _uid(), _uid()
    job = dict(request_id=rid, job_id=jid)
    r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='settling',
             study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
             error=None, progress=dict(phase='auditing'), cpu_limit=1, last_seq=2,
             pause_requested=False, cancel_requested=False, profile_id=_uid(), intent='a' * 64,
             settled=False, seq=2, accepted_sha256='0' * 64, ticket_sha256='0' * 64)
    store.save(r, exclusive=True)
    store.active = job
    store.jobs[jid] = rid
    fut = Future()
    fut.set_exception(ValueError('tampered projection digest'))
    snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False,
                latest={}, outputs={}, summary=dict(projection='0' * 64, export_sha256='0' * 64), error=None)
    store.ntop_audited(job, snap, fut)
    disk = store.request(rid)
    assert disk['state'] == 'failed' and disk['settled'] is True
    assert disk['error']['code'] == 'evidence_invalid' and store.active is None
    assert nb.recover(store, dict(request_id=rid, action='inspect'))['pending'] is False
    store.close()


def _prefixed_uuid4(prefix: str) -> str:
    return prefix + _uid()[len(prefix):]


@pytest.mark.parametrize('order', [('1', '7'), ('d', '7')])
@pytest.mark.parametrize('previous_attempts', [0, 2])
@pytest.mark.parametrize('source', ['spawn_crash', 'child_terminal', 'origin_save_fail'])
def test_v4_02_r3_first_restart_order_and_job_child_capacity(tmp_path, monkeypatch, order, previous_attempts, source):
    import os
    import time
    from contextlib import ExitStack
    from dataclasses import asdict
    from queue import Queue
    from types import SimpleNamespace
    from tm1.applications.worker import compute_settings, control, ntop_build as nb, study_store
    from tm1.applications.worker.history_store import _resolve_root_final_path
    from tm1.applications.worker.job_store import JobStore, failed, publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    origin_prefix, attempt_prefix = order
    root = tmp_path / 'ws'
    root.mkdir()
    sid = _uid() + '-1'
    jobs_root = root / 'v1' / 'jobs' / sid
    jobs_root.mkdir(parents=True)
    publish_json(root / 'v1' / 'compute_settings.json', dict(revision=1, choice=dict(mode='manual', threads=2)))
    job_store = JobStore(jobs_root)
    history = SimpleNamespace(
        root=root, _root_final_path=_resolve_root_final_path(root), v1_dir=root / 'v1',
        session_id=sid, hx=True,
        job_dir=lambda s, jid: root / 'v1' / 'jobs' / s / jid,
        on_job_settled=lambda job: None,
    )

    class RealSpawnService:
        def __init__(self):
            self.history = history
            self.store = job_store
            self.build_fingerprint = dict(engine_commit=None, digest='0' * 64, libraries=[])
            self.children = {}
            self.helper = None
            self.incoming = Queue()
            self.studies = None

        def ensure_idle(self):
            pass

        _record_settled = control.Service._record_settled
        spawn = control.Service.spawn

    service = RealSpawnService()
    store = study_store.StudyStore(service)
    service.studies = store

    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        args = _args(tmp_path / 'build', check, bundle)
        rid = _prefixed_uuid4(origin_prefix)
        args['request_id'] = rid
        work = store.base / '_ntop' / rid / 'run'
        args['work_dir'] = work
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id)
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        job = dict(request_id=rid, job_id=args['job_id'])
        accepted = dict(task=task, ntop=info, job=job, intent='a' * 64)
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=2, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent=accepted['intent'], settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        store.save(r, exclusive=True)
        store.active = job
        posts = []
        post = bridge.remote_submit

        def submit_post(*a, **kw):
            posts.append(kw['request_id'])
            return post(*a, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, accepted, args['expected_provenance_sha256'], None)

        monkeypatch.setattr(bridge, 'remote_submit', submit_post)
        staged = build.run_ntop_build(plan, remote, token=token, progress=progress, **args)
        r.update(state='publishing', staged=staged)
        store.save(r)
        aborted_ack = dict(v=1, job=r['job'], outcome='aborted', plan_sha256=plan.plan_sha256,
                           execution_sha256=check['execution_sha256'],
                           **{k: None for k in nb.DIGESTS})
        nb.ack(store, aborted_ack)

        monkeypatch.setattr(compute_settings, 'available_threads', lambda: 2)
        monkeypatch.setattr(study_store, 'available_threads', lambda: 2)
        for idx in range(previous_attempts):
            prev_id = _prefixed_uuid4('4' if idx == 0 else '5')
            nb.bind(store, dict(bind, request_id=prev_id))
            with monkeypatch.context() as patch:
                patch.setattr(service, 'spawn', lambda j: None)
                started = nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=prev_id))['job']
            store.finish(store.by_job(started), nb.failure(build.BuildError('download_pending'), None))

        prior = nb.recover(store, dict(request_id=rid, action='inspect'))['job']
        prior_ack = nb.recover(store, dict(request_id=rid, action='inspect'))['ack']

        attempt = _prefixed_uuid4(attempt_prefix)
        nb.bind(store, dict(bind, request_id=attempt))
        threads_now = [2]
        real_spawn = service.spawn
        origin_path = store.requests / (rid + '.json')
        real_replace = os.replace

        class Crash(BaseException):
            pass

        def drop_and_spawn(j):
            threads_now[0] = 1
            return real_spawn(j)

        def write_child_terminal_and_crash(j):
            outcome = failed('failed', 'history.cpu_unavailable', '当前可用线程不足。')
            outcome['summary']['not_handed_off'] = True
            publish_json(j.directory / 'terminal.json', outcome)
            raise Crash()

        fail_origin = [2]

        def fail_origin_replace(src, dst):
            if Path(dst) == origin_path and fail_origin[0] > 0:
                fail_origin[0] -= 1
                raise OSError(28, 'origin replace failed')
            return real_replace(src, dst)

        with monkeypatch.context() as patch:
            patch.setattr(compute_settings, 'available_threads', lambda: threads_now[0])
            patch.setattr(study_store, 'available_threads', lambda: threads_now[0])
            if source == 'spawn_crash':
                patch.setattr(service, 'spawn', drop_and_spawn)
                patch.setattr(store, 'settle', lambda j: (_ for _ in ()).throw(Crash()))
                with pytest.raises(Crash):
                    nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))
            elif source == 'child_terminal':
                patch.setattr(service, 'spawn', write_child_terminal_and_crash)
                with pytest.raises(Crash):
                    nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))
            else:
                # Let origin["recovery_id"] = attempt succeed first, then fail twice during withdrawal.
                def arm_then_spawn(j):
                    patch.setattr(os, 'replace', fail_origin_replace)
                    return drop_and_spawn(j)

                patch.setattr(service, 'spawn', arm_then_spawn)
                with pytest.raises(OSError):
                    nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))

        # FIRST cold restart with fresh session and fresh JobStore — must immediately index origin.
        store.close()
        job_store.close()
        new_sid = _uid() + '-2'
        new_jobs_root = root / 'v1' / 'jobs' / new_sid
        new_jobs_root.mkdir(parents=True)
        new_job_store = JobStore(new_jobs_root)
        new_history = SimpleNamespace(
            root=root, _root_final_path=_resolve_root_final_path(root), v1_dir=root / 'v1',
            session_id=new_sid, hx=True,
            job_dir=lambda s, jid: root / 'v1' / 'jobs' / s / jid,
            on_job_settled=lambda job: None,
        )
        new_service = RealSpawnService()
        new_service.history = new_history
        new_service.store = new_job_store
        cold = study_store.StudyStore(new_service)
        new_service.studies = cold

        assert not cold.invalid_requests and not cold.pending and not cold.recovering
        assert rid in cold.ntop_pending
        assert nb.capabilities(cold)['pending'] is True and rid in nb.capabilities(cold)['pending_request_ids']
        inspected = nb.recover(cold, dict(request_id=rid, action='inspect'))
        assert inspected['pending'] is True and inspected['code'] == 'download_pending'
        assert inspected['job'] == prior and inspected['ack'] == prior_ack
        assert cold.request(attempt)['error']['code'] == 'capacity'

        # Immediately fetchable on FIRST restart with POST == 1.
        monkeypatch.setattr(compute_settings, 'available_threads', lambda: 2)
        monkeypatch.setattr(study_store, 'available_threads', lambda: 2)
        final_attempt = _uid()
        nb.bind(cold, dict(bind, session_id=new_sid, request_id=final_attempt))
        with monkeypatch.context() as patch:
            patch.setattr(new_service, 'spawn', lambda j: None)
            rec_job = nb.recover(cold, dict(request_id=rid, action='fetch', recovery_id=final_attempt))['job']
        cur = cold.by_job(rec_job)
        cur_folder = cold.folder(cur)
        original = runtime.lookup_request(rid).job_id
        deadline = time.monotonic() + 5
        while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
            assert time.monotonic() < deadline
            time.sleep(0.02)
        with ExitStack() as stack:
            recovered_staged = nb._recover_run(
                cold.root, cur_folder, cold.get(cur_folder / 'accepted.json'), remote, token,
                lambda: False, lambda phase: None, stack, SimpleNamespace(),
            )
        assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
        assert posts == [rid]
        cold.close()
        new_job_store.close()


@pytest.mark.parametrize('case', [
    pytest.param('win_lock', marks=pytest.mark.windows_only),
    'read_once', 'read_persistent', 'tampered', 'non_transient_path',
])
def test_v4_01_r3_transient_audit_read_and_windows_sharing_lock(tmp_path, monkeypatch, case):
    import ctypes
    import os
    import time
    from concurrent.futures import Future
    from contextlib import ExitStack
    from dataclasses import asdict
    from queue import Queue
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb
    from tm1.applications.worker.job_store import publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    if case == 'win_lock' and os.name != 'nt':
        pytest.skip('Windows sharing-lock test requires Windows')

    store = _study_store(tmp_path, monkeypatch)
    store.service.incoming = Queue()
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        rid, jid = _uid(), _uid()
        job = dict(request_id=rid, job_id=jid)
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id,
                    execution_sha256=check['execution_sha256'])
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent='a' * 64, settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        accepted = dict(r, task=task, ntop=info, software=store.software)
        r['accepted_sha256'] = nb.digest(accepted)
        store.save(r, exclusive=True)
        store.active = job
        store.jobs[jid] = rid
        folder = store.folder(r)
        folder.mkdir(parents=True)
        store.put(folder / 'accepted.json', accepted, exclusive=True)
        work = store.base / '_ntop' / rid / 'run'
        expected_prov = bridge._sha256_file(bundle / 'provenance.json')
        posts = []
        post = bridge.remote_submit

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            return post(*a, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, dict(task=task, ntop=info, job=job, intent=r['intent']),
                             expected_prov, None)

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        staged = build.run_ntop_build(
            plan, remote, bundle_dir=bundle, staging_dir=folder / 'out', work_dir=work,
            expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
            request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
            token=token, progress=progress,
        )
        proj_path = folder / 'projection.json'
        store.put(proj_path, staged, exclusive=True)
        snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False, latest={},
                    outputs={}, summary=dict(projection=nb.digest(staged), export_sha256=expected_prov),
                    error=None)
        jobdir = store.service.history.job_dir(store.sid, jid)
        jobdir.mkdir(parents=True)
        publish_json(jobdir / 'terminal.json', snap)
        fake_job = SimpleNamespace(job_id=jid, snapshot=lambda: snap)

        if case == 'tampered':
            mutated = dict(staged, content_sha256='0' * 64)
            store.put(proj_path, mutated)

        if case == 'non_transient_path':
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_exception(ProtocolError(-32000, 'history.path_invalid', 'Symlink or reparse point rejected.'))
            store.ntop_audited(job, snap, fut)
        else:
            lock_handle = None
            real_read_text = Path.read_text
            read_fails = [1 if case == 'read_once' else 5 if case == 'read_persistent' else 0]

            def fail_read_text(self, *a, **kw):
                if self == proj_path and read_fails[0] > 0:
                    read_fails[0] -= 1
                    raise OSError(5, 'transient read fault')
                return real_read_text(self, *a, **kw)

            with monkeypatch.context() as patch:
                if case in ('read_once', 'read_persistent'):
                    patch.setattr(Path, 'read_text', fail_read_text)
                if case == 'win_lock':
                    from ctypes import wintypes

                    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
                    k32.CreateFileW.restype = wintypes.HANDLE
                    k32.CreateFileW.argtypes = [
                        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
                    ]
                    k32.CloseHandle.argtypes = [wintypes.HANDLE]
                    lock_handle = k32.CreateFileW(str(proj_path), 0x80000000, 0, None, 3, 0x80, None)
                    assert lock_handle not in (0, -1, ctypes.c_void_p(-1).value)
                try:
                    store.settle(fake_job)
                    kind, payload = store.service.incoming.get(timeout=15)
                    assert kind == 'ntop_audited'
                    cb_job, cb_snap, cb_future = payload
                    assert cb_future.exception() is not None
                finally:
                    if lock_handle is not None:
                        k32.CloseHandle(lock_handle)
                        lock_handle = None
                # For read_once / win_lock, fault is now cleared before callback runs; for read_persistent, still active.
                if case == 'read_persistent':
                    store.ntop_audited(cb_job, cb_snap, cb_future)
            if case != 'read_persistent':
                store.ntop_audited(cb_job, cb_snap, cb_future)

        disk = store.request(rid)
        if case in ('win_lock', 'read_once'):
            assert disk['state'] == 'publishing' and disk['error'] is None and not disk['settled']
            assert disk['staged']['remote_job_id'] == runtime.lookup_request(rid).job_id
            assert store.active == job and rid in store.ntop_pending
        elif case == 'read_persistent':
            assert disk['state'] == 'failed' and disk['settled'] is True and 'staged' not in disk
            assert disk['error']['code'] == 'io' and store.active is None and rid in store.ntop_pending
            assert store.snapshot(disk)['error']['recovery_code'] == 'download_pending'
            # After readability returns, user can safely fetch and re-verify the original job with POST == 1.
            for reverse in (False, True):
                store = _restart(store, reverse)
                inspected = nb.recover(store, dict(request_id=rid, action='inspect'))
                assert inspected['pending'] is True and inspected['code'] == 'download_pending'
            attempt = _uid()
            nb.bind(store, dict(bind, request_id=attempt))
            rec_job = nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))['job']
            cur = store.by_job(rec_job)
            cur_folder = store.folder(cur)
            original = runtime.lookup_request(rid).job_id
            deadline = time.monotonic() + 5
            while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
                assert time.monotonic() < deadline
                time.sleep(0.02)
            with ExitStack() as stack:
                recovered_staged = nb._recover_run(
                    store.root, cur_folder, store.get(cur_folder / 'accepted.json'), remote, token,
                    lambda: False, lambda phase: None, stack, SimpleNamespace(),
                )
            assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
        else:
            assert disk['state'] == 'failed' and disk['settled'] is True and 'staged' not in disk
            assert disk['error']['code'] == 'evidence_invalid' and store.active is None
            assert rid not in store.ntop_pending
            with pytest.raises(ProtocolError):
                nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=_uid()))
        assert posts == [rid]
        store.close()


@pytest.mark.parametrize('scenario', ['audited', 'queued', 'lookup'])
@pytest.mark.parametrize('stage', ['write', 'fsync', 'replace'])
def test_v4_08_persistent_write_fault_across_restart_same_session_recovery(tmp_path, monkeypatch, scenario, stage):
    import io
    import os
    import time
    from concurrent.futures import Future
    from contextlib import ExitStack
    from dataclasses import asdict
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb
    from tm1.applications.worker.job_store import publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    store = _study_store(tmp_path, monkeypatch)
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        rid, jid = _uid(), _uid()
        job = dict(request_id=rid, job_id=jid)
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id,
                    execution_sha256=check['execution_sha256'])
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent='a' * 64, settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        accepted = dict(r, task=task, ntop=info, software=store.software)
        r['accepted_sha256'] = nb.digest(accepted)
        store.save(r, exclusive=True)
        store.active = job
        store.jobs[jid] = rid
        folder = store.folder(r)
        folder.mkdir(parents=True)
        store.put(folder / 'accepted.json', accepted, exclusive=True)
        work = store.base / '_ntop' / rid / 'run'
        expected_prov = bridge._sha256_file(bundle / 'provenance.json')
        posts = []
        post, record = bridge.remote_submit, build._record

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            reply = post(*a, **kw)
            if scenario == 'lookup':
                raise ConnectionError('response lost')
            return reply

        def fail_queued(path, row, **kw):
            if scenario == 'queued' and row['state'] in ('queued', 'running'):
                raise OSError(28, 'disk full')
            record(path, row, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, dict(task=task, ntop=info, job=job, intent=r['intent']),
                             expected_prov, None)

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        out = folder / 'out'
        jobdir = store.service.history.job_dir(store.sid, jid)
        jobdir.mkdir(parents=True)
        if scenario == 'audited':
            staged = build.run_ntop_build(
                plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                token=token, progress=progress,
            )
            store.put(folder / 'projection.json', staged, exclusive=True)
            snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False, latest={},
                        outputs={}, summary=dict(projection=nb.digest(staged), export_sha256=expected_prov),
                        error=None)
            publish_json(jobdir / 'terminal.json', snap)
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_result(nb.verified_result(store, r, snap))
        else:
            with monkeypatch.context() as patch:
                patch.setattr(build, '_record', fail_queued)
                with pytest.raises(build.BuildError) as exc:
                    build.run_ntop_build(
                        plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                        expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                        request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                        token=token, progress=progress,
                    )
            snap = dict(nb.failure(exc.value, None), last_seq=2, pause_requested=False,
                        cancel_requested=False, latest={})
            publish_json(jobdir / 'terminal.json', snap)

        req_path = store.requests / (rid + '.json')
        real_fsync, real_replace, real_open = os.fsync, os.replace, Path.open
        # Fail BOTH saves in normal settle AND BOTH saves in first cold-start reconcile (4+ failures).
        fault_active = [True]

        def fail_fsync(fd):
            if fault_active[0]:
                raise OSError(28, 'persistent disk full on fsync')
            return real_fsync(fd)

        def fail_replace(src, dst):
            if Path(dst) == req_path and fault_active[0]:
                raise OSError(28, 'persistent disk full on replace')
            return real_replace(src, dst)

        def fail_open(self, mode='r', *a, **kw):
            handle = real_open(self, mode, *a, **kw)
            if self.parent == store.requests and self.name.startswith(f'.{rid}.json-') and 'x' in mode and fault_active[0]:
                class BrokenWriter(io.RawIOBase):
                    def write(self, data):
                        raise OSError(28, 'persistent disk full on write')

                    def close(self):
                        handle.close()

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        handle.close()

                return BrokenWriter()
            return handle

        fake_job = SimpleNamespace(job_id=jid, snapshot=lambda: snap)
        with monkeypatch.context() as patch:
            if stage == 'fsync':
                patch.setattr(os, 'fsync', fail_fsync)
            elif stage == 'replace':
                patch.setattr(os, 'replace', fail_replace)
            else:
                patch.setattr(Path, 'open', fail_open)
            with pytest.raises(OSError):
                if scenario == 'audited':
                    store.ntop_audited(job, snap, fut)
                else:
                    store.settle(fake_job)
            # First cold restart while disk fault is STILL active.
            store.close()
            cold = type(store)(store.service)
            assert not cold.invalid_requests
            assert rid in cold.pending
            # Inspect while still unwritable reports io, NOT evidence_invalid.
            with pytest.raises(ProtocolError) as err:
                nb.recover(cold, dict(request_id=rid, action='inspect'))
            assert err.value.data['code'] == 'study.io'
            assert not cold.invalid_requests and rid in cold.pending

        # Disk becomes writable IN THE SAME SESSION — no second restart required!
        inspected = nb.recover(cold, dict(request_id=rid, action='inspect'))
        assert not cold.pending and not cold.invalid_requests and inspected['pending'] is True
        if scenario == 'audited':
            assert inspected['state'] == 'publishing' and inspected['code'] == 'publish_unknown'
            assert cold.active == job
            with pytest.raises(ProtocolError):
                nb.recover(cold, dict(request_id=rid, action='fetch', recovery_id=_uid()))
        else:
            expected_rec = 'remote_unreachable' if scenario == 'queued' else 'submit_unknown'
            assert inspected['code'] == expected_rec
            original = runtime.lookup_request(rid).job_id
            deadline = time.monotonic() + 5
            while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
                assert time.monotonic() < deadline
                time.sleep(0.02)
            attempt = _uid()
            nb.bind(cold, dict(bind, request_id=attempt))
            rec_job = nb.recover(cold, dict(request_id=rid, action='fetch', recovery_id=attempt))['job']
            cur = cold.by_job(rec_job)
            cur_folder = cold.folder(cur)
            with ExitStack() as stack:
                recovered_staged = nb._recover_run(
                    cold.root, cur_folder, cold.get(cur_folder / 'accepted.json'), remote, token,
                    lambda: False, lambda phase: None, stack, SimpleNamespace(),
                )
            assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
        assert posts == [rid]
        cold.close()


def _win_exclusive_open(path: Path):
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle not in (0, -1, ctypes.c_void_p(-1).value), ctypes.get_last_error()
    return k32, handle


@pytest.mark.windows_only
@pytest.mark.parametrize('scenario', ['audited', 'queued', 'lookup'])
def test_v4_08_r4_windows_readable_unreplaceable_handle(tmp_path, monkeypatch, scenario):
    import os
    import time
    from concurrent.futures import Future
    from contextlib import ExitStack
    from dataclasses import asdict
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb, study_api
    from tm1.applications.worker.job_store import publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    if os.name != 'nt':
        pytest.skip('Windows readable-but-unreplaceable handle test requires Windows')

    store = _study_store(tmp_path, monkeypatch)
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        rid, jid = _uid(), _uid()
        job = dict(request_id=rid, job_id=jid)
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id,
                    execution_sha256=check['execution_sha256'])
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent='a' * 64, settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        accepted = dict(r, task=task, ntop=info, software=store.software)
        r['accepted_sha256'] = nb.digest(accepted)
        store.save(r, exclusive=True)
        store.active = job
        store.jobs[jid] = rid
        folder = store.folder(r)
        folder.mkdir(parents=True)
        store.put(folder / 'accepted.json', accepted, exclusive=True)
        work = store.base / '_ntop' / rid / 'run'
        expected_prov = bridge._sha256_file(bundle / 'provenance.json')
        posts = []
        post, record = bridge.remote_submit, build._record

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            reply = post(*a, **kw)
            if scenario == 'lookup':
                raise ConnectionError('response lost')
            return reply

        def fail_queued(path, row, **kw):
            if scenario == 'queued' and row['state'] in ('queued', 'running'):
                raise OSError(28, 'disk full')
            record(path, row, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, dict(task=task, ntop=info, job=job, intent=r['intent']),
                             expected_prov, None)

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        out = folder / 'out'
        jobdir = store.service.history.job_dir(store.sid, jid)
        jobdir.mkdir(parents=True)
        if scenario == 'audited':
            staged = build.run_ntop_build(
                plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                token=token, progress=progress,
            )
            store.put(folder / 'projection.json', staged, exclusive=True)
            snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False, latest={},
                        outputs={}, summary=dict(projection=nb.digest(staged), export_sha256=expected_prov),
                        error=None)
            publish_json(jobdir / 'terminal.json', snap)
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_result(nb.verified_result(store, r, snap))
        else:
            with monkeypatch.context() as patch:
                patch.setattr(build, '_record', fail_queued)
                with pytest.raises(build.BuildError) as exc:
                    build.run_ntop_build(
                        plan, remote, bundle_dir=bundle, staging_dir=out, work_dir=work,
                        expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
                        request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
                        token=token, progress=progress,
                    )
            snap = dict(nb.failure(exc.value, None), last_seq=2, pause_requested=False,
                        cancel_requested=False, latest={})
            publish_json(jobdir / 'terminal.json', snap)

        req_path = store.requests / (rid + '.json')
        fake_job = SimpleNamespace(job_id=jid, snapshot=lambda: snap)
        # Real Windows open('rb') handle: readable by Python, yet os.replace raises PermissionError(winerror=5).
        with req_path.open('rb'):
            with pytest.raises(PermissionError):
                if scenario == 'audited':
                    store.ntop_audited(job, snap, fut)
                else:
                    store.settle(fake_job)
            store.close()
            cold = type(store)(store.service)
            cold.service.studies = cold
            assert not cold.invalid_requests
            assert rid in cold.pending
            assert study_api.caps(cold.service)['owner'] == 'recovering'
            with pytest.raises(ProtocolError) as err:
                nb.recover(cold, dict(request_id=rid, action='inspect'))
            assert err.value.data['code'] == 'study.io'
            assert not cold.invalid_requests and rid in cold.pending

        # Handle closed in the SAME session — caps and inspect recover immediately without a second restart.
        caps_after = study_api.caps(cold.service)
        assert not cold.pending and not cold.invalid_requests
        if scenario == 'audited':
            assert caps_after['owner'] == 'publishing' and caps_after['active'] == job
            inspected = nb.recover(cold, dict(request_id=rid, action='inspect'))
            assert inspected['state'] == 'publishing' and inspected['code'] == 'publish_unknown'
            with pytest.raises(ProtocolError):
                nb.recover(cold, dict(request_id=rid, action='fetch', recovery_id=_uid()))
        else:
            assert caps_after['owner'] == 'idle'
            inspected = nb.recover(cold, dict(request_id=rid, action='inspect'))
            expected_rec = 'remote_unreachable' if scenario == 'queued' else 'submit_unknown'
            assert inspected['pending'] is True and inspected['code'] == expected_rec
            original = runtime.lookup_request(rid).job_id
            deadline = time.monotonic() + 5
            while bridge.remote_status(remote.origin, original, token=token)['state'] != 'completed':
                assert time.monotonic() < deadline
                time.sleep(0.02)
            attempt = _uid()
            nb.bind(cold, dict(bind, request_id=attempt))
            rec_job = nb.recover(cold, dict(request_id=rid, action='fetch', recovery_id=attempt))['job']
            cur = cold.by_job(rec_job)
            cur_folder = cold.folder(cur)
            with ExitStack() as stack:
                recovered_staged = nb._recover_run(
                    cold.root, cur_folder, cold.get(cur_folder / 'accepted.json'), remote, token,
                    lambda: False, lambda phase: None, stack, SimpleNamespace(),
                )
            assert recovered_staged['remote_job_id'] == original and recovered_staged['request_id'] == rid
        assert posts == [rid]
        cold.close()


@pytest.mark.windows_only
@pytest.mark.parametrize('boundary', ['repro_a_intent_lock', 'repro_b_ledger_lock', 'ack_intent_lock', 'settled_aborted_intent_lock'])
def test_v4_01_r4_callback_boundary_locks_and_settled_intent_isolation(tmp_path, monkeypatch, boundary):
    import os
    from concurrent.futures import Future
    from contextlib import ExitStack
    from dataclasses import asdict
    from types import SimpleNamespace
    from tm1.applications.protocol.framing import ProtocolError
    from tm1.applications.worker import ntop_build as nb, study_api
    from tm1.applications.worker.job_store import publish as publish_json
    from tm1.applications.worker.study_protocol import CONTRACT

    if os.name != 'nt':
        pytest.skip('Windows exclusive lock test requires Windows')

    store = _study_store(tmp_path, monkeypatch)
    store.service.studies = store
    plan, local, bundle, _ = _case(tmp_path, monkeypatch, 'phase_ntop', 4)
    token = 'mock-' + _uid()
    with _server(tmp_path, local, token, monkeypatch) as (remote, runtime):
        check = build.check_environment(plan, remote, work_dir=tmp_path / 'test', token=token)
        rid, jid = _uid(), _uid()
        job = dict(request_id=rid, job_id=jid)
        bind = dict(session_id=store.sid, generation=1, profile_id=plan.profile_id, mode='remote',
                    profile_revision=1, origin=remote.origin, allow_tailscale_http=False)
        task = dict(kind='ntop_build', mode='remote', profile_id=plan.profile_id,
                    execution_sha256=check['execution_sha256'])
        info = dict(plan=asdict(plan), checked=check, identity=nb.identity(bind))
        r = dict(format=CONTRACT, session_id=store.sid, job=job, kind='ntop_build', state='submitted',
                 study_id=None, attempt_id=None, revision=None, mode='remote', original_request_id=rid,
                 error=None, progress=None, cpu_limit=1, last_seq=1, pause_requested=False, cancel_requested=False,
                 profile_id=plan.profile_id, intent='a' * 64, settled=False, seq=1,
                 ticket_sha256=nb.digest(dict(task=task, ntop=info)))
        accepted = dict(r, task=task, ntop=info, software=store.software)
        r['accepted_sha256'] = nb.digest(accepted)
        store.save(r, exclusive=True)
        store.active = job
        store.jobs[jid] = rid
        folder = store.folder(r)
        folder.mkdir(parents=True)
        store.put(folder / 'accepted.json', accepted, exclusive=True)
        work = store.base / '_ntop' / rid / 'run'
        expected_prov = bridge._sha256_file(bundle / 'provenance.json')
        posts = []
        post = bridge.remote_submit

        def submit(*a, **kw):
            posts.append(kw['request_id'])
            return post(*a, **kw)

        def progress(phase):
            if phase == 'uploading':
                nb._snapshot(store.root, work, dict(task=task, ntop=info, job=job, intent=r['intent']),
                             expected_prov, None)

        monkeypatch.setattr(bridge, 'remote_submit', submit)
        staged = build.run_ntop_build(
            plan, remote, bundle_dir=bundle, staging_dir=folder / 'out', work_dir=work,
            expected_provenance_sha256=expected_prov, execution_sha256=check['execution_sha256'],
            request_id=rid, job_id=jid, confirmed_transfer_sha256=check['transfer_sha256'],
            token=token, progress=progress,
        )
        proj_path = folder / 'projection.json'
        store.put(proj_path, staged, exclusive=True)
        snap = dict(state='completed', last_seq=2, pause_requested=False, cancel_requested=False, latest={},
                    outputs={}, summary=dict(projection=nb.digest(staged), export_sha256=expected_prov),
                    error=None)
        jobdir = store.service.history.job_dir(store.sid, jid)
        jobdir.mkdir(parents=True)
        publish_json(jobdir / 'terminal.json', snap)
        intent_path = work / 'remote_intent.json'
        req_path = store.requests / (rid + '.json')
        assert intent_path.is_file() and req_path.is_file()

        if boundary == 'repro_a_intent_lock':
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_exception(OSError(5, 'projection unreadable'))
            k32, handle = _win_exclusive_open(intent_path)
            try:
                store.ntop_audited(job, snap, fut, defer_persist=True)
                assert store.active is None
                assert rid in store.ntop_index_pending
                assert not store.pending and not store.recovering
                assert study_api.caps(store.service)['owner'] == 'idle'
                with pytest.raises(ProtocolError) as err:
                    nb.recover(store, dict(request_id=rid, action='inspect'))
                assert err.value.data['code'] == 'study.io'
            finally:
                k32.CloseHandle(handle)
            inspected = nb.recover(store, dict(request_id=rid, action='inspect'))
            assert rid not in store.ntop_index_pending
            assert inspected['pending'] is True and inspected['code'] == 'download_pending'
            attempt = _uid()
            nb.bind(store, dict(bind, request_id=attempt))
            rec_job = nb.recover(store, dict(request_id=rid, action='fetch', recovery_id=attempt))['job']
            cur = store.by_job(rec_job)
            cur_folder = store.folder(cur)
            with ExitStack() as stack:
                recovered = nb._recover_run(
                    store.root, cur_folder, store.get(cur_folder / 'accepted.json'), remote, token,
                    lambda: False, lambda phase: None, stack, SimpleNamespace(),
                )
            assert recovered['remote_job_id'] == runtime.lookup_request(rid).job_id
        elif boundary == 'repro_b_ledger_lock':
            r.update(state='settling', actions=[], progress=dict(phase='auditing'), seq=r['seq'] + 1)
            store.save(r)
            fut = Future()
            fut.set_result(nb.verified_result(store, r, snap))
            k32, handle = _win_exclusive_open(req_path)
            try:
                store.ntop_audited(job, snap, fut, defer_persist=True)
                assert jid in store.deferred_audits and store.has_deferred()
                assert store.active == job
                assert study_api.caps(store.service)['owner'] == 'study'
            finally:
                k32.CloseHandle(handle)
            caps_after = study_api.caps(store.service)
            assert not store.deferred_audits and not store.has_deferred()
            assert caps_after['owner'] == 'publishing' and caps_after['active'] == job
            disk = store.request(rid)
            assert disk['state'] == 'publishing' and disk['staged']['remote_job_id'] == runtime.lookup_request(rid).job_id
            # Stale callback after active changed must be dropped cleanly.
            other_job = dict(request_id=_uid(), job_id=_uid())
            store.active = other_job
            store.ntop_audited(job, snap, fut, defer_persist=True)
            assert store.active == other_job and not store.deferred_audits
        else:
            r.update(state='publishing', staged=staged, seq=r['seq'] + 1)
            store.save(r)
            aborted_ack = dict(v=1, job=job, outcome='aborted', plan_sha256=plan.plan_sha256,
                               execution_sha256=check['execution_sha256'],
                               **{k: None for k in nb.DIGESTS})
            if boundary == 'ack_intent_lock':
                k32, handle = _win_exclusive_open(intent_path)
                try:
                    acked = nb.ack(store, aborted_ack)
                    assert acked['state'] == 'failed' and acked['settled'] is True
                    assert store.active is None and rid in store.ntop_index_pending
                    assert not store.pending and not store.recovering
                    assert study_api.caps(store.service)['owner'] == 'idle'
                    with pytest.raises(ProtocolError) as err:
                        nb.recover(store, dict(request_id=rid, action='inspect'))
                    assert err.value.data['code'] == 'study.io'
                finally:
                    k32.CloseHandle(handle)
                inspected = nb.recover(store, dict(request_id=rid, action='inspect'))
                assert inspected['pending'] is True and inspected['code'] == 'download_pending'
            else:
                nb.ack(store, aborted_ack)
                store.close()
                k32, handle = _win_exclusive_open(intent_path)
                try:
                    cold = type(store)(store.service)
                    cold.service.studies = cold
                    # Settled aborted intent lock must NOT freeze the whole workbench into recovering.
                    assert not cold.pending and not cold.recovering and not cold.invalid_requests
                    assert rid in cold.ntop_index_pending
                    assert study_api.caps(cold.service)['owner'] == 'idle'
                    with pytest.raises(ProtocolError) as err:
                        nb.recover(cold, dict(request_id=rid, action='inspect'))
                    assert err.value.data['code'] == 'study.io'
                finally:
                    k32.CloseHandle(handle)
                caps_after = study_api.caps(cold.service)
                assert caps_after['owner'] == 'idle'
                assert caps_after['ntop_build_v1']['pending'] is True
                assert rid in caps_after['ntop_build_v1']['pending_request_ids']
                inspected = nb.recover(cold, dict(request_id=rid, action='inspect'))
                assert inspected['pending'] is True and inspected['code'] == 'download_pending'
                cold.close()
                return
        assert posts == [rid]
        store.close()
