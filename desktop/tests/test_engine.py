"""Compare saved runs and the actual WebView wire digest with independent API runs."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import numpy as np
import pytest

from desktop.scripts.templates import OUTPUT, render
from tests.python.worker.client import HELLO, worker
from tests.python.worker.test_m02_contracts import _shanghai_config
from tests.python.worker.test_p2c_history_store import desktop_worker
from tm1.applications.optimization.ntop_mapping import field as control_field
from tm1.applications.worker.job_store import TERMINAL
from tm1.applications.worker.nu_policy import is_nu_only_applicability
from tm1.applications.worker.query import geometry, suggest_grid
from tm1.compute import compute
from tm1.cpp_interface import _native_geometry
from tm1.data_types.portable_data import mutable_data
from tm1.preprocess.desktop_hx import desktop_config
from tm1.file_io.config_io import load_config
from tm1.file_io.metrics_io import load_metrics
from tm1.file_io.result_io import load_result
from tm1.physical_models.tpms_phase import from_control_field
from tm1.postprocess.lattice_mesh import extract_lattice_mesh_native, trilinear_sample_cell_field
from tm1.run_control.module_ports import RunControl

DESKTOP = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get('TM1_ROOT', DESKTOP.parent))
NATIVE = os.environ['TPMSHX_NATIVE_SOLVER_EXTENSION']
TABLES = DESKTOP / 'tmp' / 'empty-tables'
TABLES.mkdir(parents=True, exist_ok=True)
SHAPES = ((121, 28), (17, 17, 17), (132, 31), (53, 24, 24), (23, 23, 23))

# Verified single-thread field digests for published native commit 21cace84
# (max rel_dQ <= 8.70e-12 and identical convergence/qualification vs aba34e75).
DIGESTS = (
    'c19ae0cfc42cf2580cd48b3f36096b2389b662dce0ee59d9c2a61736b7f23e4f',
    'e1f2a8eb028144c077abb6575e712abb2b1a6adba434a8422ab1d7d255b4aae6',
    '9d1142d9410e440f2894b985ed4b4bfb065914fb7f1d8e76cc083e6d9bd645c5',
    '5247a249d91591918787652673d875173f165b1856ad93b6cd39ac86252c2080',
    '9ab8ea89ef5506c0b77fa8593da534726cd8b44651b37f8496b7b3a4e13ed10b',
    'ac0b5b8ba9452cd136678c5cebd6f334d9031edd5160cc9e6de2ce2a75395aa7',
    '8d854bce8c241b5873fc72de37ddbe89af7c91d7bb640690ac0c3c51c79f2d60',
)


HX = json.loads((DESKTOP / 'tests/fixtures/goldens/desktop_hx_v1.json').read_text(encoding='utf-8'))


def reference_hx_v1(i):
    return desktop_config(reference(i) if i < len(SHAPES) else _shanghai_config(is_3d=i == 6))


def test_template_sources():
    assert OUTPUT.read_text(encoding='utf-8') == render()


def reference(i):
    if i in (2, 3):
        cfg = _shanghai_config(is_3d=i == 3)
    else:
        cfg = load_config(ROOT / f'examples/cases/air_{2 if i == 0 else 3}d.json')
    if i == 4:
        cfg.geometry.tpms = 'Diamond'
        cfg.fluid_A.T_in_K = 420.125
        cfg.fluid_B.T_in_K = 320.375
    g = cfg.geometry
    dh = geometry(g.tpms, g.L_cell_mm, g.t_wall_mm, g.k_s_W_mK, 'tpms')['D_h_m']
    dim = 3 if cfg.solver.Nz > 1 else 2
    grid = suggest_grid(dim, g.L_dom_m, g.H_dom_m, dh, alpha=.4, Lz_m=g.Lz_m)
    cfg.solver.Nx, cfg.solver.Ny, cfg.solver.Nz = grid['Nx'], grid['Ny'], grid['Nz']
    assert (grid['Nx'], grid['Ny'], grid['Nz'])[:dim] == SHAPES[i]
    return cfg


def field_digest(result):
    arrays = [result.grid[axis + '_edges'] for axis in result.grid['axis_order']]
    arrays.extend(result.fields[k] for k in ('Ta', 'Tb', 'Ts'))
    return hashlib.sha256(b''.join(np.asarray(a, dtype='<f8').tobytes(order='C') for a in arrays)).hexdigest()


@pytest.mark.parametrize(('shape', 'digest'), [
    ((84, 24), DIGESTS[5]),
    ((92, 14, 10), DIGESTS[6]),
])
def test_fixed_shanghai(shape, digest):
    cfg = _shanghai_config(is_3d=len(shape) == 3)
    control = RunControl(cpu_threads=1, native_library=NATIVE, native_table_directory=str(TABLES))
    _, direct, _ = compute(cfg, case_id='reference', control=control)
    assert direct.fields['Ta'].shape == shape
    assert field_digest(direct) == digest


def compare_config(folder, cfg, *, cpu_threads=1):
    control = RunControl(cpu_threads=cpu_threads, native_library=NATIVE, native_table_directory=str(TABLES))
    _, direct, metrics = compute(cfg, case_id='reference', control=control)
    saved = load_result(folder / 'results.h5')
    report = load_metrics(folder / 'metrics.json')
    assert saved.result_id == report.source_result_id
    assert direct.run_status == saved.run_status
    assert metrics.metrics == report.metrics
    design = metrics.qualification['design']
    assert design == report.qualification['design']
    assert direct.fields.keys() == saved.fields.keys()
    for k in direct.fields:
        np.testing.assert_array_equal(saved.fields[k], direct.fields[k], err_msg=k)
    assert direct.grid.keys() == saved.grid.keys()
    for name, value in direct.grid.items():
        np.testing.assert_equal(value, saved.grid[name], err_msg=name)
    expected_design = direct.metadata.get('design_fields', {})
    actual_design = saved.metadata.get('design_fields', {})
    assert expected_design.keys() == actual_design.keys()
    for name, value in expected_design.items():
        np.testing.assert_array_equal(value, actual_design[name], err_msg=name)
    digest = field_digest(direct)
    assert field_digest(saved) == digest
    return direct, saved, metrics, design, digest, actual_design


def verify(folder, i, wire=None, *, legacy=False):
    cfg = reference(i) if legacy else reference_hx_v1(i)
    recorded = load_result(folder / 'results.h5').metadata.get('runtime_resources') or {}
    threads = int(recorded.get('cpu_thread_limit', 1))
    direct, saved, metrics, design, digest, actual_design = compare_config(folder, cfg, cpu_threads=threads)
    shape = SHAPES[i] if legacy else tuple(HX[i]['shape'])
    assert saved.fields['Ta'].shape == shape
    if legacy:
        assert threads == 1 and digest == DIGESTS[i]
        nu_only = is_nu_only_applicability(metrics.qualification, direct.run_status['converged'])
        if i in (2, 3):
            assert nu_only and design['status'] == 'rejected'
    else:
        nu_only = False
        proof = mutable_data(direct.metadata['calibration_evidence'])
        assert proof == mutable_data(saved.metadata['calibration_evidence'])
        assert proof['stage'] == 'solved' and proof['policy_id'] == 'desktop_hx_v1'
        assert proof['overall']['status'] == HX[i]['status'] == 'extrapolated'
        assert any(r['code'] == 'measurement_unverified' for r in proof['overall']['reasons'])
        assert proof['resources_sha256'] == HX[i]['resources_sha256']
        assert direct.run_status['converged'] == HX[i]['converged'] and design['status'] == HX[i]['design']
        if threads == 1:
            assert digest == HX[i]['field_sha256']
            assert proof['overall']['evidence_sha256'] == HX[i]['evidence_sha256']
            assert metrics.metrics['Q'].value == HX[i]['Q_W']
        if wire is not None:
            assert wire['calibration_evidence'] == proof and wire['nuOnlyApplicability'] is False
    if wire is not None:
        assert wire['inletsK'] == [cfg.fluid_A.T_in_K, cfg.fluid_B.T_in_K]
        assert set(wire['metrics']) == {'Q', 'T_out_A', 'T_out_B', 'dP_A', 'dP_B', 'energy_imbalance_rel'}
        desc = wire['descriptor']
        assert tuple(desc['cell_shape']) == shape and desc['result_id'] == saved.result_id
        assert wire['sha256'] == digest, (i, wire['sha256'], digest)
        assert wire['nuOnlyApplicability'] is nu_only
        assert wire['status'] == design['status'] and wire['requirements'] == design['requirements']
        assert wire['converged'] == bool(direct.run_status['converged'])
        for name, m in wire['metrics'].items():
            v = metrics.metrics[name]
            assert m == dict(value=v.value, status=v.status, unit=v.spec.unit), name
    assert not any(TABLES.iterdir())
    print(shape, 'fields:', len(saved.fields), 'metrics:', len(metrics.metrics), 'wire:', digest,
          'Q:', metrics.metrics['Q'].value, 'design:', design['status'], flush=True)
    return saved, dict(fields=len(saved.fields), design_fields=len(actual_design), metrics=len(metrics.metrics),
                       qualification=design['status'], digest=digest, converged=direct.run_status['converged'])


def submit_hx(client, cfg):
    client.call('history.compute_settings', dict(action='save', expected_revision=0,
                                                choice=dict(mode='manual', threads=1)))
    preview = client.call('case.preview_grid', dict(config=cfg))
    e = client.call('case.preflight', dict(config=cfg))['calibration_evidence']
    assert e['stage'] == 'prepared'
    physics = dict(revision=1, resources_sha256=e['resources_sha256'],
                   evidence_sha256=e['overall']['evidence_sha256'])
    reply = client.call('history.submit', dict(kind='full', request_id=str(uuid4()), config=cfg, resolved=cfg,
                        source=dict(kind='file', label='reference'), physics=physics,
                        grid_summary=dict(actual_shape=preview['actual_shape'])))
    jid = reply['job']['job_id']
    job = client.wait_state(jid, TERMINAL, timeout=180)
    assert job['state'] == 'completed' and job['runtime']['cpu_limit'] == 1, job
    return job, preview, e


@pytest.mark.parametrize('i', range(7))
def test_desktop_hx_worker_matches_direct(tmp_path, i):
    cfg = reference_hx_v1(i).to_dict()
    with desktop_worker(tmp_path, f'{uuid4()}-1', hx=True) as (client, _):
        hello = client.call('protocol.hello', HELLO)
        assert hello['desktop_physics'] == 'hx-v1' and hello['phase_v2']
        assert hello['build_fingerprint']['resources_sha256'] == HX[i]['resources_sha256']
        job, preview, e = submit_hx(client, cfg)
        assert preview['actual_shape'] == HX[i]['shape']
        jid = job['job_id']
        row, = client.call('history.list', dict(visibility='visible'))['items']
        key = dict(job_id=jid, row_version=row['row_version'])
        facts = client.call('history.report_facts', key)
        assert row['nu_only_applicability'] is facts['nu_only_applicability'] is False
        solved = client.call('history.open', key)['calibration_evidence']
        assert solved == facts['calibration_evidence'] == client.call('job.status', dict(job_id=jid))['calibration_evidence']
        assert solved['overall'] == row['calibration_summary']
        folder = Path(job['outputs']['result']).parent
        client.call('sys.shutdown', {})
    saved, _ = verify(folder, i)
    assert mutable_data(saved.metadata['calibration_evidence']) == solved
    assert mutable_data(saved.metadata['parameters']['calibration_evidence']) == e


def compare_sampler(edges, fields, points):
    centers = tuple(.5 * (a[1:] + a[:-1]) for a in edges)
    positions = np.asarray(points, dtype='<f4')
    payload = [[a.tolist() for a in edges], [a.ravel().tolist() for a in fields], positions.ravel().tolist()]
    script = """
    import {readFileSync} from 'node:fs'
    import {trilinearSampleCellField} from './frontend/recolor.ts'
    const [edges,fields,points]=JSON.parse(readFileSync(0,'utf8'))
    for(const field of fields){
      const out=trilinearSampleCellField(new Float64Array(field),edges.map(a=>new Float64Array(a)),new Float32Array(points))
      process.stdout.write(Buffer.from(out.buffer))
    }
    """
    raw = subprocess.check_output(['node', '--experimental-strip-types', '--input-type=module', '-e', script],
                                  input=json.dumps(payload).encode(), cwd=DESKTOP, timeout=30)
    expected = [trilinear_sample_cell_field(a, centers, positions) for a in fields]
    np.testing.assert_array_equal(np.frombuffer(raw, '<f4'), np.asarray(expected, dtype='<f4').ravel())


def test_auto_shanghai_worker_matches_direct(tmp_path):
    from uuid import uuid4

    from tm1.applications.worker.compute_settings import desktop_cpu_limit

    cfg = reference(3)
    request = cfg.to_dict()
    limit = desktop_cpu_limit(request)
    sid = f'{uuid4()}-1'
    with desktop_worker(tmp_path, sid) as (client, _):
        client.call('protocol.hello', HELLO)
        reply = client.call('history.submit', dict(kind='full', request_id=str(uuid4()),
                            config=request, source=dict(kind='file', label='Shanghai')))
        job = client.wait_state(reply['job']['job_id'], TERMINAL, timeout=120)
        assert job['state'] == 'completed', job
        runtime = job['runtime']
        assert runtime['mode'] == 'auto' and runtime['cpu_limit'] == runtime['effective_threads'] == limit
        assert runtime['result_id']
        folder = Path(job['outputs']['result']).parent
        client.call('sys.shutdown', {})
    _, saved, *_ = compare_config(folder, cfg, cpu_threads=limit)
    assert saved.result_id == runtime['result_id']


def test_section_levels():
    rows = [[topology, cell, wall] for topology in ('Gyroid', 'Diamond')
            for cell, wall in [(7, .6), (6.75, .431), (4.25, 1.1)]]
    script = """
    import {readFileSync} from 'node:fs'
    import {levels} from './frontend/sections.ts'
    console.log(JSON.stringify(JSON.parse(readFileSync(0,'utf8')).map(row=>levels(...row))))
    """
    raw = subprocess.check_output(['node', '--experimental-strip-types', '--input-type=module', '-e', script],
                                  input=json.dumps(rows).encode(), cwd=DESKTOP, timeout=30)
    for (topology, cell, wall), pair in zip(rows, json.loads(raw), strict=True):
        c = float(_native_geometry.threshold(topology, wall / cell))
        np.testing.assert_allclose(pair, [-c, c], rtol=2e-15, atol=0)


def test_nonuniform_recolor():
    edges = [np.array(a) for a in ([0, .125, .5, 1], [0, .25, 1], [0, .75, 1])]
    points = [[.3125, .125, .875], [.3, .5, .67], [-1, 2, 0], [1, .625, .375], [.01, .25, .99]]
    values = np.random.default_rng(42).uniform(280, 380, (3, 2, 2))
    compare_sampler(edges, [values], points)
    compare_sampler([*edges[:2], np.array([0., 1.])], [values[:, :, :1]], points)


@pytest.mark.parametrize('i', range(len(SHAPES)))
def test_pipeline(tmp_path, i):
    request = reference(i).to_dict()
    with worker(tmp_path / 'jobs', native_library=NATIVE, native_table_directory=TABLES) as client:
        assert 'result.export_field_block' in client.call('protocol.hello', HELLO)['operations']
        preview = client.call('case.preview_grid', {'config': request})
        assert tuple(preview['actual_shape']) == SHAPES[i]
        job = client.call('job.submit', dict(route='run.full', cpu_limit=1, idempotency_key='test',
            args=dict(config=request, output_dir=str(tmp_path / 'run'), checkpoint_interval_s=60)))
        job = client.wait_state(job['job_id'], TERMINAL)
        assert job['state'] == 'completed', job
    saved, _ = verify(tmp_path / 'run', i, legacy=True)
    if i == 3:
        edges = [saved.grid[ax + '_edges'] for ax in 'xyz']
        points = np.random.default_rng(42).random((4096, 3)) * [a[-1] for a in edges]
        compare_sampler(edges, [saved.fields[k] for k in ('Ta', 'Tb', 'Ts')], points)


def check_clip_ray(mesh, front, clip, domain):
    # Along the isometric ray (-1, 1, -1), x+y and z+y are constant.
    origin = np.array(front['world'])
    vertices = mesh.positions.astype(np.float64)
    uv = vertices[:, [0, 2]] + vertices[:, 1:2] - (origin[[0, 2]] + origin[1])
    triangles = uv[mesh.indices]
    candidates = ((triangles.min(axis=1) <= 0) & (triangles.max(axis=1) >= 0)).all(axis=1)
    ids = mesh.indices[candidates]
    a, b, c = uv[ids].transpose(1, 0, 2)

    def det(p, q):
        return p[:, 0] * q[:, 1] - p[:, 1] * q[:, 0]

    areas = np.column_stack([det(b, c), det(c, a), det(a, b)])
    total = areas.sum(axis=1)
    hit = ((areas >= 0).all(axis=1) | (areas <= 0).all(axis=1)) & (total != 0)
    weights = areas[hit] / total[hit, None]
    points = np.einsum('ij,ijk->ik', weights, vertices[ids[hit]])
    np.testing.assert_allclose(points[points[:, 1].argmin()], origin, rtol=0, atol=1e-12)
    assert origin[1] < clip['threshold']
    retained = np.flatnonzero(points[:, 1].astype(np.float32) >= clip['threshold'])
    nearest = retained[points[retained, 1].argmin()]
    np.testing.assert_allclose(points[nearest], clip['back']['world'], rtol=0, atol=1e-12)
    v0, v1, v2 = vertices[ids[hit][nearest]]
    assert np.cross(v1 - v0, v2 - v0) @ [-1, 1, -1] > 0  # Back face.
    limit = np.float32(.08 * domain[0])
    assert np.float32(clip['tipProbe']['world'][0]) <= limit < points[:, 0].astype(np.float32).min()


def reference_mesh(cfg, topology, phase, saved, sample_shape=None):
    plan = None
    if saved is None:
        g = cfg.geometry
        domain = (g.L_dom_m, g.H_dom_m, g.Lz_m)
        cell, wall, delta = g.L_cell_mm, g.t_wall_mm, g.delta_levelset
        centers = None
        source = cfg.to_dict()
        source['geometry']['tpms'] = topology
        controls = control_field(source)
        plan = from_control_field(controls, depth_mm=1000 * g.Lz_m if controls.ctrl_z is None else None, delta=delta)
    else:
        params = saved.metadata['parameters']
        assert params['tpms_type'] == topology
        design = saved.metadata['design_fields']
        cell, wall = design['L_field_m'] * 1e3, design['t_field_m'] * 1e3
        delta = params['delta_levelset']
        edges = [saved.grid[ax + '_edges'] for ax in 'xyz']
        domain = tuple(a[-1] for a in edges)
        centers = tuple((a[1:] + a[:-1]) * .5 for a in edges)
    mesh = extract_lattice_mesh_native(topology=topology, phase=phase, detail='low', domain_m=domain,
                                       L_mm=cell, t_mm=wall, delta=delta, centers_m=centers,
                                       phase_plan=plan, wall_rule='normal_offset_v2', sample_shape=sample_shape)
    return mesh, domain, centers


@pytest.mark.parametrize('layout,topology,delta', [('', 'Gyroid', 0.0), ('XY', 'Gyroid', 0.01), ('XYZ', 'Diamond', -0.01)])
def test_graded_mesh_blocks(tmp_path, layout, topology, delta):
    from tests.python.worker.test_desktop_hx_matrix import cfg

    case = cfg(layout=layout, top=topology, delta=delta)
    with desktop_worker(tmp_path, f'{uuid4()}-1', hx=True) as (client, _):
        client.call('protocol.hello', HELLO)
        job, _, _ = submit_hx(client, case.to_dict())
        result = load_result(Path(job['outputs']['result']))
        for saved in (None, result):
            params = dict(phase='S', detail='low')
            if saved is None:
                desc = client.call('geometry.export_lattice_mesh', dict(params, config=case.to_dict()))
                assert desc['source'] == 'config' and desc['field'] is None
            else:
                desc = client.call('result.export_surface_mesh', dict(params, job_id=job['job_id'], field='Ts',
                                                                      expected_result_id=saved.result_id))
                assert desc['source'] == 'result' and desc['result_id'] == saved.result_id
            mesh, domain, centers = reference_mesh(case, topology, 'S', saved, tuple(desc['sample_shape']))
            np.testing.assert_array_equal(desc['domain_m'], domain)
            assert desc['format'] == 'tm1.surface-mesh/0' and desc['wall_rule'] == 'normal_offset_v2'
            assert desc['delta'] == delta and desc['phase_plan_sha256'] == mesh.phase_plan_sha256
            assert desc['source_mode'] == mesh.source_mode and desc['warnings_zh'] == list(mesh.warnings_zh)
            expected = b''.join(a.tobytes() for a in (mesh.positions, mesh.normals, mesh.indices))
            if saved is not None:
                values = trilinear_sample_cell_field(saved.fields['Ts'], centers, mesh.positions)
                expected += values.astype('<f4').tobytes()
            block, = (tmp_path / 'v1/exchange').rglob(desc['resource_id'] + '.bin')
            assert len(expected) == desc['byte_length'] and block.read_bytes() == expected
            assert client.call('result.release_block', dict(resource_id=desc['resource_id']))['released']
            assert not block.exists()
        client.call('sys.shutdown', {})


def check_mesh(shot, cfg, topology, phase, saved=None, field=None, probe=None, clip=None):
    transfer = shot['transfers']
    desc = transfer['descriptor']
    assert desc['format'] == 'tm1.surface-mesh/0' and desc['topology'] == topology
    assert desc['phase'] == phase and desc['detail'] == 'low'
    assert shot['occupied'] > 100 and shot['geometries'] == 3 and shot['textures'] == int(saved is not None)
    if saved is None:
        assert desc['source'] == 'config' and desc['field'] is field is None
    else:
        assert desc['source'] == 'result' and desc['result_id'] == saved.result_id
    mesh, domain, centers = reference_mesh(cfg, topology, phase, saved)
    np.testing.assert_array_equal(desc['domain_m'], domain)
    assert desc['wall_rule'] == mesh.wall_rule == 'normal_offset_v2'
    assert desc['phase_plan_sha256'] == mesh.phase_plan_sha256
    assert desc['source_mode'] == mesh.source_mode and desc['warnings_zh'] == list(mesh.warnings_zh)
    assert mesh.vertex_count == desc['vertex_count'] and mesh.triangle_count == desc['triangle_count']
    h = hashlib.sha256()
    for a in (mesh.positions, mesh.normals, mesh.indices):
        h.update(a)
    assert h.hexdigest() == transfer['geometryHash'], (topology, phase, field, 'geometry')
    size = mesh.nbytes
    if saved is not None:
        wire = trilinear_sample_cell_field(saved.fields[desc['field']], centers, mesh.positions).astype('<f4')
        h.update(wire)
        size += wire.nbytes
        assert transfer['displayField'] == field
        origin = min(saved.fields[name].min() for name in ('Ta', 'Tb', 'Ts'))
        assert transfer['displayOrigin'] == origin
        values = (trilinear_sample_cell_field(saved.fields[field], centers, mesh.positions) - origin).astype('<f4')
        assert hashlib.sha256(values).hexdigest() == transfer['displayHash']
        probes = [probe] if probe else []
        if clip:
            check_clip_ray(mesh, probe, clip, domain)
            probes.extend([clip['back'], clip['tipProbe']])
        for point in probes:
            v = point['vertex']
            ids, weights = v['indices'], np.array(v['weights'])
            assert v['field'] == field and np.any(np.all(mesh.indices == ids, axis=1))
            np.testing.assert_allclose(weights @ mesh.positions[ids], point['world'], rtol=0, atol=1e-12)
            np.testing.assert_allclose(origin + weights @ values[ids], v['value'], rtol=0, atol=1e-10)
    assert h.hexdigest() == transfer['lastHash'] and size == desc['byte_length'], (topology, phase, field)
    return size


def check_physical(report, label, saved, cfg):
    fields = saved.fields
    sample = report[label + ' physical']
    index = tuple(sample['index'])
    dim = len(index)
    expected = [fields[k][index] for k in ('Ta', 'Tb', 'Ts', 'P_report_A', 'P_report_B')]
    for side in 'AB':
        expected.append(fields['vmag_' + side][index] if dim == 3 else
                        np.hypot(fields['uc' + side][index], fields['vc' + side][index]))
    expected.extend(fields[k + 'cB'][index] for k in 'uvw'[:dim])
    np.testing.assert_array_equal(expected, sample['values'])
    if dim == 2:
        return
    scene = report[label + ' scene']
    edges = [saved.grid[ax + '_edges'] for ax in 'xyz']
    centers = tuple((a[1:] + a[:-1]) * .5 for a in edges)
    mesh = extract_lattice_mesh_native(topology=cfg.geometry.tpms, phase='S', detail='low',
                                       domain_m=tuple(a[-1] for a in edges), L_mm=cfg.geometry.L_cell_mm,
                                       t_mm=cfg.geometry.t_wall_mm, delta=0, centers_m=centers, wall_rule='normal_offset_v2')
    for mode in ('exterior', 'lattice', 'clipped'):
        for row in scene[mode]:
            p = row['p']
            a = fields[row['code']]
            origin = a.min()
            assert row['origin'] == origin
            if mode == 'exterior':
                assert row['value'] == a[tuple(p['index'])]
                values = (a - origin).astype('<f4')
            else:
                values = (trilinear_sample_cell_field(a, centers, mesh.positions) - origin).astype('<f4')
                v = p['vertex']
                assert v['field'] == row['code']
                np.testing.assert_allclose(origin + np.array(v['weights']) @ values[v['indices']], row['value'],
                                           rtol=0, atol=1e-10)
            assert hashlib.sha256(values.tobytes()).hexdigest() == row['hash']
    rows = scene['domains']['rows']
    assert len(rows) == 8
    for phase in 'AB':
        channel = extract_lattice_mesh_native(topology=cfg.geometry.tpms, phase=phase, detail='low',
                                              domain_m=tuple(a[-1] for a in edges), L_mm=cfg.geometry.L_cell_mm,
                                              t_mm=cfg.geometry.t_wall_mm, delta=0, centers_m=centers, wall_rule='normal_offset_v2')
        for prefix in ('P_report_', 'vmag_'):
            code = prefix + phase
            values = fields[code]
            origin = values.min()
            samples = trilinear_sample_cell_field(values, centers, channel.positions)
            digest = hashlib.sha256((samples - origin).astype('<f4')).hexdigest()
            for mode in (1, 2):
                assert dict(phase=phase, mode=mode, code=code, origin=origin, hash=digest) in rows


def check_scene(report, label, saved, i):
    cfg = reference_hx_v1(i)
    setup, scene = report[label + ' setup'], report[label + ' scene']
    meshes = []
    assert scene['shell']['geometries'] == 3 and scene['shell']['textures'] == 2
    clip, solid = scene['clip'], scene['solid']
    assert [cut['name'] for cut in clip['cuts']] == ['Y', 'X', 'Z']
    assert clip['full']['hash'] == solid['hash'] and clip['full']['transfers'] == solid['transfers']
    for cut in clip['cuts']:
        assert cut['half']['hash'] == cut['restored']['hash'] != cut['moved']['hash']
        assert cut['half']['hash'] != solid['hash']
        for shot in (cut['half'], cut['moved'], cut['restored']):
            assert shot['geometries'] == 3 and shot['textures'] == 1
            assert shot['transfers'] == solid['transfers']
    for key, topology, phase in [('gyroid', 'Gyroid', 'S'), ('diamond', 'Diamond', 'S'),
                                 ('a', 'Diamond', 'A'), ('b', 'Diamond', 'B'), ('final', cfg.geometry.tpms, 'S')]:
        meshes.append(check_mesh(setup[key], cfg, topology, phase))
    if i == 1:
        meshes.append(check_mesh(report['stale'], cfg, 'Diamond', 'A'))
    for p in (scene['shellProbe'], scene['meshProbe'], scene['recoloredProbe'], clip['back'], clip['tipProbe']):
        index = tuple(p['index'])
        for axis, x, j in zip('xyz', p['world'], index, strict=True):
            a = saved.grid[axis + '_edges']
            assert a[0] <= x <= a[-1] and j == min(np.searchsorted(a, x, side='right') - 1, len(a) - 2)
        np.testing.assert_array_equal([saved.fields[k][index] for k in ('Ta', 'Tb', 'Ts')], p['values'])
        assert ('vertex' in p) == (p is not scene['shellProbe'])
    for phase, field in [('A', 'Ta'), ('B', 'Tb')]:
        shot = scene['domains'][phase.lower()]
        assert shot['transfers']['descriptor']['field'] == field
        meshes.append(check_mesh(shot, cfg, cfg.geometry.tpms, phase, saved, field))
    wire = scene['locked']['transfers']
    assert wire['consumed'] == solid['transfers']['consumed'] + 2
    assert wire['descriptor'] == solid['transfers']['descriptor']
    for key in ('recolored', 'restored', 'repeated'):
        for attr in ('described', 'opened', 'consumed', 'geometryRebuilds', 'lastHash', 'geometryHash', 'descriptor'):
            assert scene[key]['transfers'][attr] == wire[attr]
    check_mesh(scene['recolored'], cfg, cfg.geometry.tpms, 'S', saved, 'Ta', scene['recoloredProbe'])
    assert scene['restored']['transfers']['displayHash'] == wire['displayHash']
    assert solid['transfers']['descriptor']['field'] == 'Ts'
    meshes.append(check_mesh(solid, cfg, cfg.geometry.tpms, 'S', saved, 'Ts', scene['meshProbe'], clip))
    # The active wire seed stays Tb or Ts when the view projects Ta on a cached mesh.
    for key, phase, seed in [('b', 'B', 'Tb'), ('again', 'S', 'Ts')]:
        transfer = scene[key]['transfers']
        assert transfer['descriptor']['field'] == seed
        for counter in ('described', 'opened', 'consumed'):
            assert transfer[counter] == wire[counter]
        check_mesh(scene[key], cfg, cfg.geometry.tpms, phase, saved, 'Ta')
    assert report[label + ' cleanup'] == dict(geometries=0, textures=0)
    return meshes


def check_history(report, saved):
    history = report['history']
    assert history['before'] == history['after'] and history['after'][0] == '11' and '392.75' in history['after']
    assert history['pixels'] == report['initialPixels'] and len(history['pixels']) == 3
    for restored, original in zip((history['first'], history['second']), report['cases'][:2], strict=True):
        for key in ('grid', 'summary', 'status'):
            assert restored[key] == original[key]
        wire = restored['wire']
        for key in ('sha256', 'metrics', 'inletsK', 'converged', 'requirements', 'status', 'nuOnlyApplicability', 'calibration_evidence'):
            assert wire[key] == original['wire'][key]
        desc = wire['descriptor']
        for key in ('job_id', 'result_id', 'cell_shape', 'format'):
            assert desc[key] == original['wire']['descriptor'][key]
        assert desc['resource_id'] != original['wire']['descriptor']['resource_id']
    scene = report[report['cases'][1]['label'] + ' scene']
    for key in ('shell', 'solid'):
        assert history[key]['hash'] == scene[key]['hash']
    solid, channel = (history[k]['transfers'] for k in ('solid', 'channel'))
    assert history['channel']['hash'] == scene['domains']['a']['hash']
    for key in ('described', 'opened', 'consumed', 'geometryRebuilds'):
        assert channel[key] == solid[key] + 1
    for transfer, original in [(solid, scene['solid']), (channel, scene['domains']['a'])]:
        assert transfer['descriptor']['job_id'] == history['second']['wire']['descriptor']['job_id']
        assert transfer['descriptor']['resource_id'] != original['transfers']['descriptor']['resource_id']
        for key in ('geometryHash', 'lastHash', 'displayHash'):
            assert transfer[key] == original['transfers'][key]
    cfg = reference_hx_v1(1)
    return [check_mesh(history['solid'], cfg, cfg.geometry.tpms, 'S', saved, 'Ts'),
            check_mesh(history['channel'], cfg, cfg.geometry.tpms, 'A', saved, 'Ta')]


def check_job_inlets(job_file, inlets):
    config = json.loads(job_file.read_text(encoding='utf8'))['args']['config']
    assert inlets == [config[side]['T_in_K'] for side in ('fluid_A', 'fluid_B')]


def check_replay(job_file, benchmark):
    job = benchmark['job']
    assert benchmark['passed'] and job['id'] == job_file.parent.name
    check_job_inlets(job_file, job['inletsK'])
    terminal = json.loads((job_file.parent / 'terminal.json').read_text(encoding='utf8'))
    report = load_metrics(Path(terminal['outputs']['metrics']))
    assert job['result'] == report.source_result_id
    for key, item in job['metrics'].items():
        m = report.metrics[key]
        assert item == dict(value=m.value, status=m.status, unit=m.spec.unit)


def check_webview(v1):
    report = json.loads((v1 / 'self-check.json').read_text(encoding='utf-8'))
    assert report['passed'], report.get('error')
    assert len(report['cases']) == len(SHAPES)
    rows, meshes = [], []
    files = list((v1 / 'runs').glob('*/run-*/metrics.json'))
    by_id = {load_metrics(p).source_result_id: p.parent for p in files}
    for i, item in enumerate(report['cases']):
        wire = item['wire']
        folder = by_id[wire['descriptor']['result_id']]
        check_job_inlets(folder.parent / 'jobs' / wire['descriptor']['job_id'] / 'job.json', wire['inletsK'])
        saved, row = verify(folder, i, wire)
        check_physical(report, item['label'], saved, reference_hx_v1(i))
        if len(SHAPES[i]) == 3:
            meshes.extend(check_scene(report, item['label'], saved, i))
        if i == 1:
            meshes.extend(check_history(report, saved))
        rows.append(row)
    stats = report['transfers']
    assert stats['consumed'] == len(meshes) == 27 and stats['discarded'] == 1
    assert stats['described'] == stats['opened'] == len(meshes) + 1 and stats['pending'] == stats['errors'] == 0
    groups = report['groupTransfers']
    assert groups['described'] == groups['consumed'] + 1 and groups['discarded'] == 1 and not groups['errors']
    assert not any((v1 / 'exchange').iterdir())
    assert not list((v1 / 'runs').glob('*/tables/*'))
    return rows, meshes


if __name__ == '__main__':
    import sys
    from workspace_lab import Lab
    check_webview(Lab(sys.argv[1]).v1)
