"""Check, build and audit a staged Route 2 notebook. The caller owns publication."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import threading
import time
from urllib.parse import quote
import uuid

from . import bridge, exe_trust, probes

FORMAT = 'tm1.ntop-build/1'
ARTIFACTS = ('model.ntop', 'probe_values.csv', 'output.json', 'inputs.json', 'job_probes.csv')
_LICENSE = threading.Lock()


@dataclass(frozen=True, kw_only=True)
class BuildPlan:
    plan_sha256: str
    source_sha256: str
    revision: int
    topology: str
    plan_K: int
    stage: str
    profile_id: str
    profile_revision: int
    warning_sha256: str | None = None
    t_shell_mm: float | None = None
    include_implicit: bool = False


@dataclass(frozen=True, repr=False)
class Local:
    exe: Path
    templates_dir: Path


@dataclass(frozen=True, repr=False)
class Remote:
    origin: str
    allow_tailscale_http: bool = False


class BuildError(RuntimeError):
    """Keep the diagnostic separate from the private job ID."""

    def __init__(self, code, *, remote_job_id=None, details=None):
        self.code = code
        self.remote_job_id = remote_job_id
        self.details = details
        super().__init__(code)


@contextmanager
def _errors(default):
    try:
        yield
    except BuildError:
        raise
    except bridge.VolumeError as exc:
        details = exc.details
        if 'observed' in details and not math.isfinite(details['observed']):
            details = dict(condition=details['condition'])
        raise BuildError('volume_failed', details=details) from None
    except probes.ProbeSchemaError as exc:
        raise BuildError('probe_failed', details=exc.details) from None
    except (bridge.Cancelled, InterruptedError):
        raise BuildError('cancelled') from None
    except TimeoutError:
        raise BuildError('build_timeout') from None
    except OSError as exc:
        if exc.errno == 28:
            raise BuildError('disk_full') from None
        if (
            not isinstance(exc, (FileNotFoundError, IsADirectoryError, NotADirectoryError))
            and (exc.errno in (5, 11, 16) or getattr(exc, 'winerror', None) in (21, 23, 32, 33, 1117))
        ):
            raise BuildError('io') from None
        raise BuildError(default) from None
    except Exception as exc:
        if default == 'volume_failed':
            raise BuildError(default, details=dict(condition='shape')) from None
        if default == 'probe_failed':
            raise BuildError(default, details=dict(metric='schema')) from None
        code = str(exc)
        if code not in ('credential_required', 'untrusted_transport', 'cancel_unknown', 'capacity',
                        'remote_unreachable', 'request_conflict', 'template_mismatch', 'engine_unavailable'):
            code = default
        raise BuildError(code) from None


def _progress(phase, progress, cancel):
    bridge.checkpoint(cancel)
    if progress:
        progress(phase)
    bridge.checkpoint(cancel)


def load_policy():
    return bridge.read_json(Path(__file__).with_name('policy.json').read_bytes())


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value, version=4)) != value:
        raise BuildError('invalid')


def _select(plan, policy):
    _uuid(plan.profile_id)
    if (not bridge._is_sha256_hex(plan.plan_sha256) or not bridge._is_sha256_hex(plan.source_sha256)
            or plan.warning_sha256 is not None and not bridge._is_sha256_hex(plan.warning_sha256)
            or any(type(n) is not int or n < 0 for n in (plan.revision, plan.profile_revision))
            or type(plan.include_implicit) is not bool or plan.stage not in bridge.VOLUME_ORDER):
        raise BuildError('invalid')
    if plan.stage == 'shell_ntop':
        if bridge._positive(plan.t_shell_mm) <= 2 * bridge._compute_shell_eta_mm(plan.stage, None):
            raise BuildError('invalid')
    elif plan.t_shell_mm is not None:
        raise BuildError('invalid')
    matches = [t for t in policy['templates'] if (t['topology'], t['stage']) == (plan.topology, plan.stage)]
    if len(matches) != 1:
        raise BuildError('template_missing')
    entry = matches[0]
    if (type(plan.plan_K) is not int or plan.plan_K not in entry['accepted_plan_K']
            or entry['filename'] != bridge._resolve_stage_template(plan.stage, plan.topology, '')):
        raise BuildError('template_mismatch')
    return entry


def bind_schema(schema, entry, version):
    """Keep only approved schema fields. Discard path defaults, titles and descriptions."""
    if (schema.get('protocol') != bridge.PROTOCOL_VERSION or schema.get('template') != entry['filename']
            or schema.get('template_sha256') != entry['sha256'] or type(schema.get('exit_code')) is not int
            or schema['exit_code'] != 0):
        raise BuildError('schema_mismatch')
    stage = entry['stage']
    inputs = []
    fields = []
    for item in schema['input_template']['inputs']:
        if (set(item) - {'name', 'type', 'units', 'required', 'value', 'description'}
                or item.get('required', True) is not True):
            raise BuildError('schema_mismatch')
        fields.append([item['name'], item['type'], item.get('units'), True])
        inputs.append({k: item[k] for k in ('name', 'type', 'units') if k in item})
    if len(fields) != len(bridge._EXACT_INPUTS_BY_STAGE[stage]) or {x[0] for x in fields} != bridge._EXACT_INPUTS_BY_STAGE[stage]:
        raise BuildError('schema_mismatch')
    bridge._strict_volumes(schema['output_template'], stage)
    output = {'name': 'Volumes_mm3', 'type': 'list<real>', 'version': [1, 0, 0], 'order': list(bridge.VOLUME_ORDER[stage])}
    digest = bridge._canonical_json_sha256([fields, output, version])
    if digest != entry['input_schema_sha256'] or output != entry['output_contract']:
        raise BuildError('schema_mismatch')
    return {'exit_code': 0, 'template': entry['filename'], 'template_sha256': entry['sha256'],
            'input_template': {'inputs': inputs}}


def _remote_options(profile, token):
    bridge._check_token(token)
    return {'token': token, 'allow_tailscale_http': profile.allow_tailscale_http}


def _remote_schema(profile, token, policy, entry, cancel):
    opts = _remote_options(profile, token)
    if (type(profile.allow_tailscale_http) is not bool or profile.allow_tailscale_http
            and policy['transport']['allow_explicit_tailscale_http'] is not True):
        raise BuildError('untrusted_transport')
    base = bridge.validate_origin(profile.origin, allow_tailscale_http=profile.allow_tailscale_http)
    health = bridge.remote_json(base, '/health', cancel=cancel, timeout_s=15, **opts)
    if health['status'] != 'ok':
        raise BuildError('remote_unreachable')
    with _errors('engine_untrusted'):
        version = exe_trust.parse_version(health['ntopcl_version'], policy)
    items = bridge.remote_json(base, '/v1/templates', cancel=cancel, timeout_s=15, **opts)
    name = entry['filename']
    matches = [t for t in items['templates'] if t['name'].casefold() == name.casefold()]
    if not matches:
        raise BuildError('template_missing')
    if (len(matches) != 1 or matches[0]['name'] != name or type(matches[0]['bytes']) is not int
            or matches[0]['bytes'] != entry['bytes'] or matches[0]['sha256'] != entry['sha256']):
        raise BuildError('template_mismatch')
    schema = bridge.remote_json(base, f'/v1/templates/{quote(name, safe="")}/schema',
                                timeout_s=125, cancel=cancel, **opts)
    return schema, version, bridge._canonical_json_sha256([base, profile.allow_tailscale_http])


def _environment_result(plan, policy, entry, mode, version, identity):
    target = [plan.stage, None if plan.t_shell_mm is None else struct.pack('>d', plan.t_shell_mm).hex()]
    policy_sha = bridge._canonical_json_sha256(policy)
    digest = bridge._canonical_json_sha256([
        FORMAT, plan.source_sha256, plan.revision, plan.plan_sha256, plan.warning_sha256,
        plan.include_implicit, target, plan.topology, plan.plan_K, mode, plan.profile_id, plan.profile_revision,
        identity, version, policy_sha, entry['sha256'], entry['input_schema_sha256'], policy['audit_version'],
    ])
    result = dict(mode=mode, stage=plan.stage, topology=plan.topology, engine_version=version,
                  execution_sha256=digest, policy_sha256=policy_sha, template=entry['filename'],
                  template_sha256=entry['sha256'], schema_sha256=entry['input_schema_sha256'],
                  template_verified=True, schema_verified=True, template_K=entry['template_K'], plan_K=plan.plan_K)
    if mode == 'remote':
        result['transfer_sha256'] = bridge._canonical_json_sha256([
            digest, plan.profile_id, identity,
            list(bridge._V2_IMPLICIT_NAMES if plan.include_implicit else bridge._V2_BASE_NAMES),
            'job_probes.csv', '_bridge_inputs.json',
        ])
    return result


@contextmanager
def _checked(plan, profile, policy, token, work_dir, cancel):
    with _errors('invalid'):
        entry = _select(plan, policy)
    if isinstance(profile, Remote):
        with _errors('remote_unreachable'):
            raw, version, identity = _remote_schema(profile, token, policy, entry, cancel)
        with _errors('schema_mismatch'):
            schema = bind_schema(raw, entry, version)
        yield _environment_result(plan, policy, entry, 'remote', version, identity), schema, None
    elif isinstance(profile, Local) and not token:
        with _errors('template_missing'):
            if not bridge._ordinary(profile.templates_dir, directory=True):
                raise BuildError('template_mismatch')
            candidates = [p for p in profile.templates_dir.iterdir() if p.name.casefold() == entry['filename'].casefold()]
            if not candidates:
                raise BuildError('template_missing')
            if len(candidates) != 1 or candidates[0].name != entry['filename']:
                raise BuildError('template_mismatch')
            template = candidates[0]
        with _errors('engine_untrusted'), bridge.license_slot(_LICENSE, cancel), \
                exe_trust.trusted_executable(profile.exe, policy, work_dir, cancel=cancel) as (exe, identity, version):
            with _errors('schema_mismatch'):
                raw = bridge.inspect_schema([exe], template, work_dir, expected_sha256=entry['sha256'],
                                            expected_bytes=entry['bytes'], cancel=cancel)
                schema = bind_schema(raw, entry, version)
            with _errors('output_invalid'):
                yield _environment_result(plan, policy, entry, 'local', version, identity), schema, (exe, template)
    else:
        raise BuildError('invalid')


def check_environment(plan: BuildPlan, profile: Local | Remote, *, work_dir: Path, token='',
                      cancel=None, progress=None) -> dict:
    """Check one approved combination. Do not create a modeling job."""
    with _errors('invalid'):
        _progress('checking', progress, cancel)
        work_dir.mkdir(parents=True, exist_ok=True)
        with _checked(plan, profile, load_policy(), token, work_dir, cancel) as (checked, _, _):
            bridge.checkpoint(cancel)
            return checked


def _bind_job(job, checked, request_id, digest, job_id=None):
    actual = job['job_id']
    bridge._job_path(actual)
    if (job['protocol'] != bridge.PROTOCOL_VERSION or job.get('request_id', request_id) != request_id
            or job.get('manifest_digest', digest) != digest or job_id is not None and actual != job_id
            or job['template'] != checked['template'] or job['template_sha256'] != checked['template_sha256']
            or job['save_notebook'] is not True
            or job['state'] not in ('queued', 'running', 'completed', 'cancelled', 'failed', 'interrupted')):
        raise BuildError('output_invalid')
    return actual


def _record(work_dir, row, *, first=False):
    """Persist the intent before POST and each recovery fact before the next step."""
    path = work_dir / 'remote_intent.json'
    temp = work_dir / f'.{uuid.uuid4().hex}.tmp'
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(row, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    if first:
        # A partial first write must never look like a submitted request.
        if os.name == 'nt':
            os.rename(temp, path)
        else:
            os.link(temp, path)
            temp.unlink()
    else:
        os.replace(temp, path)


def persist_intent(work_dir, row, *, first=False):
    try:
        _record(work_dir, row, first=first)
    except OSError as exc:
        # Keep the confirmed ID in the private child terminal if the journal lags.
        raise BuildError('disk_full' if exc.errno == 28 else 'io',
                         remote_job_id=row['job_id']) from None


def _wait(seconds, cancel):
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        bridge.checkpoint(cancel)
        time.sleep(min(left, 0.05))


def _stop_remote(profile, opts, job_id, bind, code):
    end = time.monotonic() + 10
    try:
        try:
            job = bridge.remote_cancel(profile.origin, job_id, timeout_s=3, **opts)
        except (RuntimeError, OSError):
            job = bridge.remote_status(profile.origin, job_id, timeout_s=2, **opts)
        bind(job, job_id)
        while job['state'] in ('queued', 'running') and time.monotonic() < end:
            _wait(0.15, None)
            job = bridge.remote_status(profile.origin, job_id, timeout_s=2, **opts)
            bind(job, job_id)
    except Exception:
        raise BuildError('cancel_unknown') from None
    if job['state'] == 'completed':
        raise BuildError('save_cancelled' if code == 'cancelled' else 'download_pending')
    if job['state'] == 'failed':
        raise BuildError('output_invalid')
    if job['state'] != 'cancelled':
        raise BuildError('cancel_unknown')
    raise BuildError(code)


def _validate_files(job, checked, limits):
    if job['state'] != 'completed' or type(job['exit_code']) is not int or job['exit_code'] != 0:
        raise BuildError('output_invalid')
    files = {}
    names = [checked['template'], 'probe_values.csv', 'output.json']
    for item in job['output_files']:
        if (set(item) != {'name', 'bytes', 'sha256'} or item['name'] in files
                or item['name'] not in (*names, 'ntopcl.log') or type(item['bytes']) is not int
                or item['bytes'] < 0 or not bridge._is_sha256_hex(item['sha256'])):
            raise BuildError('output_invalid')
        files[item['name']] = item
    if (any(name not in files or files[name]['bytes'] == 0 for name in names)
            or files[names[0]]['sha256'] == checked['template_sha256']
            or files[names[0]]['bytes'] > limits['model_bytes']
            or files[names[2]]['bytes'] > limits['output_json_bytes']
            or sum(files[n]['bytes'] for n in names[1:]) > limits['evidence_bytes']):
        raise BuildError('output_invalid')
    return [files[n] for n in names]


def _remote_build(profile, token, request_id, checked, receipt, prepared, work_dir, limits, cancel, progress):
    opts = _remote_options(profile, token)
    manifest = receipt['upload_manifest']
    template = checked['template']
    digest = bridge.request_digest(manifest, prepared['inputs'], checked['stage'], template, checked['template_sha256'])
    intent = dict(request_id=request_id, manifest_digest=digest, template_sha256=checked['template_sha256'],
                  execution_sha256=checked['execution_sha256'], inputs_sha256=receipt['inputs_sha256'],
                  provenance_sha256=receipt['provenance_sha256'], job_id=None, state='submitting')

    def bind(job, job_id=None):
        return _bind_job(job, checked, request_id, digest, job_id)

    with tempfile.TemporaryFile(dir=work_dir) as archive:
        bridge.pack_verified_upload(archive, Path(receipt['upload_dir']), manifest, prepared['inputs'], cancel=cancel)
        if archive.tell() > limits['upload_bytes']:
            raise BuildError('capacity')
        _progress('uploading', progress, cancel)
        persist_intent(work_dir, intent, first=True)
        bridge.checkpoint(cancel)
        try:
            job = bridge.remote_submit(profile.origin, template=template, template_sha256=checked['template_sha256'],
                                       request_id=request_id, stage=checked['stage'], archive=archive,
                                       cancel=cancel, timeout_s=120, **opts)
            job_id = bind(job)
        except Exception as exc:
            if str(exc) in ('credential_required', 'request_conflict'):
                raise BuildError(str(exc)) from None
            raise BuildError('submit_unknown') from None
    intent.update(job_id=job_id, state=job['state'])
    persist_intent(work_dir, intent)
    end = time.monotonic() + limits['timeout_s']
    interval = 0.15
    try:
        while job['state'] in ('queued', 'running'):
            _progress('queued' if job['state'] == 'queued' else 'modeling', progress, cancel)
            _wait(interval, cancel)
            if time.monotonic() >= end:
                _stop_remote(profile, opts, job_id, bind, 'build_timeout')
            interval = min(interval * 1.5, 2)
            job = bridge.remote_status(profile.origin, job_id, cancel=cancel, timeout_s=15, **opts)
            bind(job, job_id)
    except (bridge.Cancelled, InterruptedError):
        _stop_remote(profile, opts, job_id, bind, 'cancelled')
    if job['state'] == 'cancelled':
        raise BuildError('cancelled')
    if job['state'] == 'interrupted':
        raise BuildError('remote_unreachable')
    if job['state'] == 'failed' and job.get('error') == 'build_timeout':
        raise BuildError('build_timeout')
    members = _validate_files(job, checked, limits)
    intent.update(state='completed', output_files=members)
    persist_intent(work_dir, intent)
    outputs = work_dir / 'outputs'
    with _errors('io'):
        outputs.mkdir()
    try:
        _progress('downloading', progress, cancel)
        for member in members:
            bridge.fetch_verified_file(profile.origin, job_id, member, outputs / member['name'],
                                       max_bytes=member['bytes'], cancel=cancel, **opts)
    except (bridge.Cancelled, InterruptedError):
        raise BuildError('save_cancelled') from None
    except OSError as exc:
        raise BuildError({28: 'disk_full', 5: 'io'}.get(exc.errno, 'download_pending')) from None
    except Exception:
        raise BuildError('download_pending') from None
    if bridge._canonical_json_sha256(bridge._bounded_json(outputs / 'output.json')) != bridge._canonical_json_sha256(job['output_json']):
        raise BuildError('output_invalid')
    return job_id, members


def _local_build(local, checked, receipt, prepared, work_dir, limits, cancel, progress):
    exe, template = local
    outputs = work_dir / 'outputs'
    outputs.mkdir()
    bridge.snapshot_template(template, work_dir / 'template_snapshot.ntop', expected_sha256=checked['template_sha256'])
    rendered = bridge._render_inputs_payload(prepared['inputs'], input_dir=Path(receipt['upload_dir']),
                                              output_dir=outputs, job_dir=work_dir)
    with (work_dir / 'input.json').open('x', encoding='utf-8') as stream:
        json.dump(rendered, stream, ensure_ascii=False, allow_nan=False)
    _progress('modeling', progress, cancel)
    if bridge.collect_manifest(Path(receipt['upload_dir'])) != receipt['upload_manifest']:
        raise BuildError('stale_source')
    code, _, _ = bridge.execute_notebook([exe], work_dir, checked['template'], checked['template_sha256'],
                                         timeout_s=limits['timeout_s'], cancel=cancel)
    job = dict(state='completed', exit_code=code, output_files=bridge.collect_manifest(outputs))
    return None, _validate_files(job, checked, limits)


def _validate_plan(mapping, plan, entry):
    warnings = mapping['warnings_zh']
    warning_sha = bridge._canonical_json_sha256([mapping['plan_sha256'], warnings]) if warnings else None
    qc = mapping['qc']
    distortion = qc['distortion']
    checks = distortion['checks']
    if (mapping['plan_sha256'] != plan.plan_sha256 or mapping['source']['source_sha256'] != plan.source_sha256
            or warning_sha != plan.warning_sha256 or mapping['tpms']['topology'] != plan.topology
            or mapping['tpms']['phase_rule'] != entry['phase_rule'] or mapping['phase']['algorithm'] != entry['phase_rule']
            or mapping['wall']['wall_rule'] != entry['wall_rule'] or mapping['formula']['version'] != 'tm1.ntop-formula/2'
            or any(type(mapping[k]['K']) is not int or mapping[k]['K'] != plan.plan_K for k in ('wall', 'formula'))
            or mapping['implicit']['requested'] is not plan.include_implicit
            or qc['coverage'] != 'full_voxel' or qc['refinement']['passed'] is not True
            or distortion['unresolved_count'] != 0
            or not {'condition', 'determinant', 'period_error', 'rotation_deg', 'row_cosine'} <= set(checks)
            or any(c['state'] not in ('pass', 'warn') for c in checks.values())):
        raise BuildError('stale_source')


def audit_build(mapping, stage, output_path, probe_path, *, t_shell_mm=None, cancel=None):
    """Audit original notebook outputs against the sealed plan."""
    with _errors('volume_failed'):
        bridge.checkpoint(cancel)
        data = bridge._bounded_json(output_path)
        volume = bridge.validate_volumes(data, strict=True, stage=stage, domain_mm=mapping['domain_mm'],
                                         t_shell_mm=t_shell_mm)
    with _errors('probe_failed'):
        bridge.checkpoint(cancel)
        table = probes.verify_probe_csv(mapping['formula']['probes'], probe_path,
                                        L_ref_mm=mapping['fields']['L']['min_mm'],
                                        t_min_mm=mapping['formula']['t_min'], cancel=cancel)
        if not table['passed']:
            raise BuildError('probe_failed', details=table['details'])
        bridge.checkpoint(cancel)
        summary = dict(count=table['count'], passed=True, max_xyz_mm=table['max_xyz_err_mm'],
                       max_phase_rad=table['max_phase_err_rad'], max_grad_rel=table['max_grad_spectral_err_rel'],
                       max_surface_frac=table['max_surface_err_frac'], max_error_rows=table['max_error_rows'],
                       diagnostics=table['projection_diagnostics_checked'], foot_points=table['foot_points_checked'])
    return {**volume, 'probes': summary}


def _copy(source, dest, member, cancel):
    if not bridge._ordinary(source) or source.stat().st_size != member['bytes']:
        raise BuildError('output_invalid')
    digest = hashlib.sha256()
    with source.open('rb') as src, dest.open('xb') as dst:
        while chunk := src.read(1 << 20):
            bridge.checkpoint(cancel)
            if dst.tell() + len(chunk) > member['bytes']:
                raise BuildError('output_invalid')
            dst.write(chunk)
            digest.update(chunk)
        if dst.tell() != member['bytes'] or digest.hexdigest() != member['sha256']:
            raise BuildError('output_invalid')


def _member(path):
    if not bridge._ordinary(path) or not path.stat().st_size:
        raise BuildError('output_invalid')
    return dict(name=path.name, bytes=path.stat().st_size, sha256=bridge._sha256_file(path))


def _rows(bundle, artifacts):
    return [[role, m['name'], m['bytes'], m['sha256']]
            for role, members in (('bundle', bundle), ('root', artifacts)) for m in members]


def _seal(plan, checked, receipt, prepared, policy, request_id, job_id, remote_id, members, work_dir,
          staging_dir, cancel, progress):
    bundle = staging_dir / 'bundle'
    by_name = {m['name']: m for m in receipt['upload_manifest']}
    files = [by_name[name] for name in prepared['ordered_names']]
    if bundle != prepared['bundle_dir']:
        bundle.mkdir()
        for member in files:
            name = member['name']
            _copy(Path(receipt['upload_dir']) / name, bundle / name, member, cancel)
    for member, name in zip(members, ARTIFACTS[:3], strict=True):
        _copy(work_dir / 'outputs' / member['name'], staging_dir / name, member, cancel)
    for name, data in [('inputs.json', prepared['inputs_bytes']), ('job_probes.csv', prepared['job_probes'])]:
        with (staging_dir / name).open('xb') as stream:
            stream.write(data)
    _progress('auditing', progress, cancel)
    mapping = prepared['mapping']
    audit = audit_build(mapping, plan.stage, staging_dir / 'output.json', staging_dir / 'probe_values.csv',
                        t_shell_mm=plan.t_shell_mm, cancel=cancel)
    artifacts = [_member(staging_dir / name) for name in ARTIFACTS]
    expected_artifacts = [dict(m, name=n) for m, n in zip(members, ARTIFACTS[:3], strict=True)]
    expected_artifacts.extend([dict(name='inputs.json', bytes=len(prepared['inputs_bytes']),
                                    sha256=receipt['inputs_sha256']), by_name['job_probes.csv']])
    if artifacts != expected_artifacts:
        raise BuildError('output_invalid')
    rows = _rows(files, artifacts)
    content = bridge._canonical_json_sha256(rows)
    tree = dict(format=FORMAT, bundle=dict(format=mapping['format'], include_implicit=plan.include_implicit,
                                           files=files), artifacts=artifacts)
    summary = dict(format=FORMAT, request_id=request_id, job_id=job_id, remote_job_id=remote_id,
                   plan_sha256=plan.plan_sha256, warning_sha256=plan.warning_sha256,
                   provenance_sha256=prepared['provenance_sha256'], content_sha256=content,
                   **checked, **audit)
    public = dict(**summary, source_sha256=plan.source_sha256, revision=plan.revision,
                  mapping_sha256=prepared['mapping_sha256'], phase_plan_sha256=receipt['phase_plan_sha256'],
                  domain_mm=receipt['domain_mm'], t_shell_mm=plan.t_shell_mm, eta_mm=receipt['eta_mm'],
                  port_boxes_mm=receipt['port_boxes_mm'], audit_version=policy['audit_version'],
                  thresholds=dict(closure=bridge.MAX_CLOSURE, xyz_mm=probes.MAX_XYZ,
                                  phase_rad_exclusive=probes.MAX_PHASE, grad_rel=probes.MAX_GRAD,
                                  surface_frac=probes.MAX_SURFACE),
                  volume_order=list(bridge.VOLUME_ORDER[plan.stage]), inputs_sha256=receipt['inputs_sha256'],
                  upload_manifest=receipt['upload_manifest'], bundle=tree['bundle'], artifacts=artifacts)
    raw = (json.dumps(public, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')) + '\n').encode()
    limits = policy['limits']
    if (sum(m['bytes'] for m in artifacts[1:]) + len(raw) > limits['evidence_bytes']
            or sum(row[2] for row in rows) + len(raw) > limits['total_bytes']):
        raise BuildError('capacity')
    bridge.checkpoint(cancel)
    with (staging_dir / 'build_receipt.json').open('xb') as stream:
        stream.write(raw)
    proof = dict(name='build_receipt.json', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    tree['receipt'] = proof
    projection = dict(**summary, tree=tree, receipt_sha256=proof['sha256'],
                      tree_sha256=bridge._canonical_json_sha256(_rows(files, [*artifacts, proof])))
    verify_tree(staging_dir, projection, cancel=cancel)
    return projection


def verify_tree(directory: Path, projection: dict, *, cancel=None):
    """Recheck staged bytes against an independently bound projection before publication."""
    with _errors('output_invalid'):
        tree = projection['tree']
        bundle = directory / 'bundle'
        names = bridge._V2_IMPLICIT_NAMES if tree['bundle']['include_implicit'] else bridge._V2_BASE_NAMES
        if (not bridge._ordinary(directory, directory=True) or not bridge._ordinary(bundle, directory=True)
                or {p.name for p in directory.iterdir()} != {*ARTIFACTS, 'bundle', 'build_receipt.json'}
                or {p.name for p in bundle.iterdir()} != set(names) or tree['format'] != FORMAT):
            raise BuildError('output_invalid')
        files = []
        for name in names:
            bridge.checkpoint(cancel)
            files.append(_member(bundle / name))
        artifacts = [_member(directory / name) for name in ARTIFACTS]
        proof = _member(directory / 'build_receipt.json')
        if (files != tree['bundle']['files'] or artifacts != tree['artifacts'] or proof != tree['receipt']
                or projection['receipt_sha256'] != proof['sha256']
                or projection['provenance_sha256'] != files[-1]['sha256']
                or projection['content_sha256'] != bridge._canonical_json_sha256(_rows(files, artifacts))
                or projection['tree_sha256'] != bridge._canonical_json_sha256(_rows(files, [*artifacts, proof]))):
            raise BuildError('output_invalid')
        bridge.checkpoint(cancel)


def run_ntop_build(plan: BuildPlan, profile: Local | Remote, *, bundle_dir: Path, staging_dir: Path,
                   work_dir: Path, expected_provenance_sha256: str, execution_sha256: str,
                   request_id: str, job_id: str, confirmed_transfer_sha256=None, token='',
                   cancel=None, progress=None) -> dict:
    """Build into private staging only. The caller supplies the trusted preview and provenance."""
    with _errors('invalid'):
        _uuid(request_id)
        _uuid(job_id)
        if not bridge._is_sha256_hex(expected_provenance_sha256) or not bridge._is_sha256_hex(execution_sha256):
            raise BuildError('invalid')
        policy = load_policy()
        limits = policy['limits']
        entry = _select(plan, policy)
        _progress('revalidating', progress, cancel)
        work_dir = work_dir.absolute()
        staging_dir = staging_dir.absolute()
        work_dir.mkdir(parents=True, exist_ok=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        if (not bridge._ordinary(work_dir, directory=True) or not bridge._ordinary(staging_dir, directory=True)
                or not bridge._ordinary(bundle_dir, directory=True) or any(work_dir.iterdir())
                or work_dir.is_relative_to(staging_dir) or staging_dir.is_relative_to(work_dir)
                or list(staging_dir.iterdir()) != ([staging_dir / 'bundle'] if bundle_dir.absolute() == staging_dir / 'bundle' else [])):
            raise BuildError('path_denied')
        if sum(p.lstat().st_size for p in bundle_dir.iterdir()) > limits['bundle_bytes']:
            raise BuildError('capacity')
    with _errors('output_invalid'), _checked(plan, profile, policy, token, work_dir, cancel) as (checked, schema, local):
        if (execution_sha256 != checked['execution_sha256']
                or confirmed_transfer_sha256 != checked.get('transfer_sha256')):
            raise BuildError('build_changed')
        _progress('packing', progress, cancel)
        with _errors('stale_source'):
            receipt = bridge.prepare_remote_job(
                bundle_dir=bundle_dir, stage=plan.stage, run_dir=work_dir / 'preparation', schema_doc=schema,
                t_shell_mm=plan.t_shell_mm, expected_template_sha256=entry['sha256'],
                expected_provenance_sha256=expected_provenance_sha256, persist_receipt=False, cancel=cancel)
            prepared = bridge.verify_preparation(receipt, expected_provenance_sha256=expected_provenance_sha256,
                                                 schema_doc=schema, cancel=cancel)
            _validate_plan(prepared['mapping'], plan, entry)
        if local:
            remote_id, members = _local_build(local, checked, receipt, prepared, work_dir, limits, cancel, progress)
        else:
            remote_id, members = _remote_build(profile, token, request_id, checked, receipt, prepared,
                                               work_dir, limits, cancel, progress)
        with _errors('io' if remote_id else 'output_invalid'):
            return _seal(plan, checked, receipt, prepared, policy, request_id, job_id, remote_id, members,
                         work_dir, staging_dir, cancel, progress)
